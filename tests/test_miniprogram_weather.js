const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const { pageDependencies } = require('./helpers/miniprogram.cjs');

function source(page, extension) {
  return fs.readFileSync(path.join(__dirname, '../miniprogram/pages', page, 'index.' + extension), 'utf8');
}

function mountPage(name, respond) {
  let page;
  const copies = [];
  const events = [];
  const toasts = [];
  const wx = {
    getStorageSync: () => 'test-token',
    showToast({ title }) { toasts.push(title); },
    setClipboardData({ data, success }) { copies.push(data); success(); },
  };
  const request = { async api(options) {
    if (options.path === '/mp/api/v1/events') events.push(options.data);
    else return respond(options);
  } };
  vm.runInNewContext(source(name, 'js'), {
    wx, require: pageDependencies(wx, request), Page: (value) => { page = value; },
  });
  page.setData = (data) => Object.assign(page.data, data);
  return { page, copies, events, toasts };
}

function deferredRequest() {
  let resolve;
  let reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

// 直接取页面温度行的绑定表达式，检查数值和缺测时的可见性。
function temperatureLine(name, data) {
  const [, attributes, line] = source(name, 'wxml').match(/<view\b([^>]*)>\s*(最高 [^\n<]+)\s*<\/view>/);
  const guard = attributes.match(/wx:if="{{(.*?)}}"/);
  if (guard && !vm.runInNewContext(guard[1], data)) return null;
  return line.trim().replace(/{{(.*?)}}/g, (_, expr) => vm.runInNewContext(expr, data));
}

function elderBadge(today) {
  const badges = source('elders', 'wxml').matchAll(/<view wx:(?:if|elif|else)(?:="{{(.*?)}}")?[^>]*>(天气待核实|高温|低温|未触发高低温提醒)<\/view>/g);
  for (const [, condition, label] of badges) {
    if (!condition || vm.runInNewContext(condition, { item: { today } })) return label;
  }
}

const cold = { weather_available: true, trigger: 'cold', temperature_max: 4, temperature_min: 0 };
const unavailable = { ...cold, weather_available: false };

test('老人列表仅在天气可用时展示站内冷热提醒和温度，保留零度', () => {
  for (const today of [undefined, {}, unavailable, { ...cold, is_mock: true }]) {
    assert.equal(elderBadge(today), '天气待核实');
    assert.equal(temperatureLine('elders', { item: { today } }), null);
  }
  assert.equal(elderBadge(cold), '低温');
  assert.equal(elderBadge({ ...cold, trigger: 'heat' }), '高温');
  assert.equal(elderBadge({ ...cold, trigger: null }), '未触发高低温提醒');
  assert.equal(temperatureLine('elders', { item: { today: cold } }), '最高 4°C · 最低 0°C');
});

test('预警页独立展示官方预警，已核验的零度和单项缺测可以并存', async () => {
  let result = { weather: unavailable, warnings: [{ title: '大风预警' }] };
  const { page } = mountPage('alerts', () => {
    if (result instanceof Error) throw result;
    return result;
  });
  await page.onLoad({ pair_id: '1' });
  assert.equal(page.data.warnings[0].title, '大风预警');
  assert.equal(temperatureLine('alerts', page.data), null);
  assert.match(source('alerts', 'wxml'), /天气待核实/);
  result = { weather: { weather_available: true, temperature_max: null }, warnings: [{ title: '大风预警' }] };
  await page.loadAlerts(1);
  assert.equal(page.data.warnings[0].title, '大风预警');
  assert.equal(temperatureLine('alerts', page.data), null);
  result = { weather: { weather_available: true, temperature_max: 0, temperature_min: null }, warnings: [] };
  await page.loadAlerts(1);
  assert.equal(temperatureLine('alerts', page.data), '最高 0°C · 最低 待核实');
  assert.equal(page.data.warnings.length, 0);
  result = new Error('offline');
  await page.loadAlerts(1);
  assert.equal(page.data.warnings, null);
  assert.equal(temperatureLine('alerts', page.data), null);
});

test('提醒沿用服务端冷热判断，最低零度可展示和复制', async () => {
  let today = cold;
  const { page, copies, events } = mountPage('template', () => [{ pair_id: 1, today }]);
  await page.onLoad({ pair_id: '1' });
  assert.match(page.data.message, /低温提醒.*最低约 0°C/);
  assert.equal(temperatureLine('template', page.data), '最高 4°C · 最低 0°C');
  await page.copyMessage();
  assert.equal(copies[0], page.data.message);
  assert.equal(events[0].meta.trigger, 'cold');
  today = { ...cold, trigger: 'heat', temperature_max: 37 };
  await page.loadTemplate(1);
  assert.match(page.data.message, /高温提醒.*最高约 37°C/);
  today = { ...cold, trigger: null, temperature_max: 20, temperature_min: 12 };
  await page.loadTemplate(1);
  assert.match(page.data.message, /最低约 12°C，最高约 20°C/);
});

test('提醒刷新中、缺测或请求失败时均不能复制旧文案或记录复制事件', async () => {
  let result = [{ pair_id: 1, today: cold }];
  const { page, copies, events } = mountPage('template', () => result);
  await page.onLoad({ pair_id: '1' });
  for (const today of [unavailable, {}, { ...cold, is_mock: true }]) {
    result = [{ pair_id: 1, today }];
    await page.loadTemplate(1);
    assert.equal(page.data.message, '');
    await page.copyMessage();
  }
  result = [{ pair_id: 1, today: cold }];
  await page.loadTemplate(1);
  const pending = deferredRequest();
  result = pending.promise;
  const refresh = page.loadTemplate(1);
  await page.copyMessage();
  pending.reject(new Error('offline'));
  await refresh;
  assert.equal(page.data.message, '');
  await page.copyMessage();
  assert.equal(copies.length, 0);
  assert.equal(events.length, 0);
  assert.match(source('template', 'wxml'), /disabled="{{!message}}"/);
});

test('较早的天气响应不能在新请求失败后恢复旧提醒', async () => {
  const pending = deferredRequest();
  let result = pending.promise;
  const { page, copies, events } = mountPage('template', () => result);
  const earlier = page.onLoad({ pair_id: '1' });
  result = [];
  await page.loadTemplate(1);
  pending.resolve([{ pair_id: 1, today: cold }]);
  await earlier;
  await page.copyMessage();
  assert.equal(page.data.message, '');
  assert.equal(copies.length, 0);
  assert.equal(events.length, 0);
});

test('老人列表重进期间清除旧天气，刷新失败与已核验的空列表分别提示', async () => {
  let result = { data: [{ pair_id: 1, today: cold }], page: 1, has_more: true };
  const { page } = mountPage('elders', () => result);
  await page.onShow();
  assert.equal(elderBadge(page.data.elders[0].today), '低温');
  const pending = deferredRequest();
  result = pending.promise;
  const refresh = page.onShow();
  const visibleDuringRefresh = page.data.elders.length;
  pending.reject(new Error('offline'));
  await refresh;
  assert.equal(visibleDuringRefresh, 0);
  assert.equal(page.data.elders.length, 0);
  assert.equal(page.data.hasMore, false);
  const [, emptyText] = source('elders', 'wxml').match(/{{([^}]*还没有添加老人[^}]*)}}/);
  assert.doesNotMatch(vm.runInNewContext(emptyText, page.data), /还没有添加老人/);
  result = {};
  await page.onShow();
  assert.equal(page.data.page, 0);
  result = { data: [], page: 1, has_more: false };
  await page.onShow();
  assert.match(vm.runInNewContext(emptyText, page.data), /还没有添加老人/);
});

test('老人列表返回时先刷新第一页，迟到的翻页不能恢复旧天气', async () => {
  const firstPage = { data: [{ pair_id: 1, today: cold }], page: 1, has_more: true };
  let result = firstPage;
  const paths = [];
  const { page } = mountPage('elders', (options) => { paths.push(options.path); return result; });
  await page.onShow();
  const pendingMore = deferredRequest();
  result = pendingMore.promise;
  const more = page.loadMore();
  assert.equal(page.data.elders[0].pair_id, 1);
  const pendingRefresh = deferredRequest();
  result = pendingRefresh.promise;
  const refresh = page.onShow();
  pendingMore.resolve({ data: [{ pair_id: 2, today: cold }], page: 2, has_more: false });
  await more;
  const rowsWhileLoading = page.data.elders.length;
  const loading = page.data.loading;
  pendingRefresh.resolve({ data: [{ pair_id: 3, today: unavailable }], page: 1, has_more: false });
  await refresh;
  assert.deepEqual(paths.map((value) => value.split('page=')[1]), ['1', '2', '1']);
  assert.equal(loading, true);
  assert.equal(rowsWhileLoading, 0);
  assert.equal(page.data.elders.length, 1);
  assert.equal(page.data.elders[0].pair_id, 3);
  assert.equal(elderBadge(page.data.elders[0].today), '天气待核实');
});

test('旧预警请求不可覆盖最新失败结果，退出后迟到的错误不再提示', async () => {
  const pending = deferredRequest();
  let result = pending.promise;
  const { page, toasts } = mountPage('alerts', () => {
    if (result instanceof Error) throw result;
    return result;
  });
  const earlier = page.onLoad({ pair_id: '1' });
  result = new Error('offline');
  await page.loadAlerts(1);
  pending.resolve({ weather: cold, warnings: [{ title: '旧寒潮预警' }] });
  await earlier;
  assert.equal(page.data.warnings, null);
  assert.equal(temperatureLine('alerts', page.data), null);

  const leaving = deferredRequest();
  result = leaving.promise;
  const finalLoad = page.loadAlerts(1);
  page.onUnload();
  leaving.reject(new Error('offline'));
  await finalLoad;
  assert.deepEqual(toasts, ['加载失败']);
});

test('北京时间跨年、无效日期、发布时间和预警有效期分别处理', async () => {
  const warnings = [
    { start_time: '2026-12-31T15:05:00Z', end_time: '2026-12-31T17:05:00Z', raw: { onset: '2027-01-01T00:30:00+08:00' } },
    { start_time: '2026-05-03T12:00:00Z', raw: { pubTime: '2026-05-03T12:00:00Z' } },
    { start_time: '2026-02-30T12:00:00Z', end_time: '2026-04-01T18:00:00' },
    { start_time: '2026-04-08T13:00+08:00', end_time: '2026-04-08T09:00+08:00' },
  ];
  const { page } = mountPage('alerts', () => ({ warnings }));
  await page.onLoad({ pair_id: '1' });
  const [valid, published, bad, reversed] = page.data.warnings;
  assert.equal(valid.validity, '预警有效期 2026年12月31日 23:05 至 2027年1月1日 01:05（北京时间）');
  assert.equal(valid.onsetText, '2027年1月1日 00:30（北京时间）');
  for (const view of [published, bad, reversed]) assert.match(view.validity, /预警有效期还没核实/);
  assert.match(source('alerts', 'wxml'), /这次查询没有返回预警/);
});

test('称呼可识别才写爸妈，提醒不包含姓名和详细地址，复制不等于已发', async () => {
  const member = { name: '称呼占位', relation: '其他' };
  const row = { pair_id: 1, member, location_query: '门牌占位', today: cold };
  const { page, copies, toasts } = mountPage('template', () => [row]);
  await page.onLoad({ pair_id: '1' });
  await page.copyMessage();
  assert.match(copies[0], /您今天打算出门吗/);
  assert.doesNotMatch(copies[0], /您，|占位|点这里|已发送/);
  assert.match(toasts.at(-1), /已复制，请到微信里发给家人/);
  member.relation = '母亲';
  await page.loadTemplate(1);
  assert.match(page.data.message, /妈，今天要出门吗/);
  assert.match(page.data.message, /要我帮忙就给我打电话。$/);
  for (const temperature_min of [null, '0', NaN, 5]) {
    row.today = { ...cold, temperature_min };
    await page.loadTemplate(1);
    await page.copyMessage();
    assert.equal(page.data.message, '');
    assert.equal(copies.length, 1);
  }
});

test('六个入口使用统一名称，解除绑定说明不混同关闭提醒', () => {
  const pages = ['alerts', 'bind-token', 'elders', 'elder-edit', 'settings', 'template'];
  for (const name of pages) {
    const title = JSON.parse(source(name, 'json')).navigationBarTitleText;
    assert.doesNotMatch(title + source(name, 'wxml'), /API Token|绑定 Token|监测对象|话术|Tmax|Tmin|退出绑定/);
  }
  assert.match(source('bind-token', 'wxml'), /个人设置.*生成绑定码/);
  assert.match(source('settings', 'wxml'), /微信提醒接收码（UID）/);
  assert.match(source('settings', 'wxml'), /解除小程序绑定会撤销当前绑定码，不会关闭自动推送或删除家人档案/);
  assert.match(source('template', 'wxml'), /<text selectable>{{message}}/);
  const styles = fs.readFileSync(path.join(__dirname, '../miniprogram/app.wxss'), 'utf8');
  assert.match(styles, /\.btn-primary\s*{\s*background: #f68b33;\s*color: #2a1a0f;/i);
});

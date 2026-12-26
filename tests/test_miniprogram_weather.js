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
  const binding = { token: 'test-token', redirects: [] };
  const wx = {
    getStorageSync: () => binding.token,
    removeStorageSync() { binding.token = ''; },
    reLaunch({ url }) { binding.redirects.push(url); },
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
  return { page, copies, events, toasts, binding };
}

function deferredRequest() {
  let resolve;
  let reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

// 直接取页面温度行的绑定表达式，检查数值和缺测时的可见性。
function temperatureLine(name, data) {
  const [, attributes, line] = source(name, 'wxml').match(/<view\b([^>]*)>\s*(Tmax [^\n<]+)\s*<\/view>/);
  const guard = attributes.match(/wx:if="{{(.*?)}}"/);
  if (guard && !vm.runInNewContext(guard[1], data)) return null;
  return line.trim().replace(/{{(.*?)}}/g, (_, expr) => vm.runInNewContext(expr, data));
}

function elderBadge(today) {
  const badges = source('elders', 'wxml').matchAll(/<view wx:(?:if|elif|else)(?:="{{(.*?)}}")?[^>]*>(天气更新中|高温|寒潮|正常)<\/view>/g);
  for (const [, condition, label] of badges) {
    if (!condition || vm.runInNewContext(condition, { item: { today } })) return label;
  }
}

const cold = { weather_available: true, trigger: 'cold', temperature_max: 4, temperature_min: 0 };
const unavailable = { ...cold, weather_available: false };

test('老人列表仅在天气可用时展示正常、冷热和温度，保留零度', () => {
  for (const today of [undefined, {}, unavailable, { ...cold, is_mock: true }]) {
    assert.equal(elderBadge(today), '天气更新中');
    assert.equal(temperatureLine('elders', { item: { today } }), null);
  }
  assert.equal(elderBadge(cold), '寒潮');
  assert.equal(elderBadge({ ...cold, trigger: 'heat' }), '高温');
  assert.equal(elderBadge({ ...cold, trigger: null }), '正常');
  assert.equal(temperatureLine('elders', { item: { today: cold } }), 'Tmax 4 · Tmin 0');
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
  assert.match(source('alerts', 'wxml'), /天气更新中/);
  result = { weather: { weather_available: true, temperature_max: null }, warnings: [{ title: '大风预警' }] };
  await page.loadAlerts(1);
  assert.equal(page.data.warnings[0].title, '大风预警');
  assert.equal(temperatureLine('alerts', page.data), null);
  result = { weather: { weather_available: true, temperature_max: 0, temperature_min: null }, warnings: [] };
  await page.loadAlerts(1);
  assert.equal(temperatureLine('alerts', page.data), 'Tmax 0 · Tmin -');
  assert.equal(page.data.warnings.length, 0);
  result = new Error('offline');
  await page.loadAlerts(1);
  assert.equal(page.data.warnings, null);
  assert.equal(temperatureLine('alerts', page.data), null);
});

test('话术沿用服务端冷热判断，最低零度可展示和复制', async () => {
  let today = cold;
  const { page, copies, events } = mountPage('template', () => [{ pair_id: 1, today }]);
  await page.onLoad({ pair_id: '1' });
  assert.match(page.data.message, /寒潮提醒.*最低约 0°C/);
  assert.equal(temperatureLine('template', page.data), 'Tmax 4 · Tmin 0');
  await page.copyMessage();
  assert.equal(copies[0], page.data.message);
  assert.equal(events[0].meta.trigger, 'cold');
  today = { ...cold, trigger: 'heat', temperature_max: 37 };
  await page.loadTemplate(1);
  assert.match(page.data.message, /高温提醒.*最高约 37°C/);
  today = { ...cold, trigger: null, temperature_max: 20, temperature_min: 12 };
  await page.loadTemplate(1);
  assert.match(page.data.message, /日常提醒/);
});

test('话术刷新中、缺测或请求失败时均不能复制旧文案或记录复制事件', async () => {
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

test('较早的天气响应不能在新请求失败后恢复旧话术', async () => {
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
  assert.equal(elderBadge(page.data.elders[0].today), '寒潮');
  const pending = deferredRequest();
  result = pending.promise;
  const refresh = page.onShow();
  const visibleDuringRefresh = page.data.elders.length;
  pending.reject(new Error('offline'));
  await refresh;
  assert.equal(visibleDuringRefresh, 0);
  assert.equal(page.data.elders.length, 0);
  assert.equal(page.data.hasMore, false);
  const [, emptyText] = source('elders', 'wxml').match(/{{([^}]*暂无老人[^}]*)}}/);
  assert.doesNotMatch(vm.runInNewContext(emptyText, page.data), /暂无老人/);
  result = {};
  await page.onShow();
  assert.equal(page.data.page, 0);
  result = { data: [], page: 1, has_more: false };
  await page.onShow();
  assert.match(vm.runInNewContext(emptyText, page.data), /暂无老人/);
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
  assert.equal(elderBadge(page.data.elders[0].today), '天气更新中');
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

for (const [state, advance] of [
  ['同凭证的新请求已成功', (page) => page.onShow()],
  ['页面已卸载', (page) => page.onUnload()],
]) {
  test(`老人列表${state}，迟到的 401 保留凭证和当前页面`, async () => {
    const pending = deferredRequest();
    let result = pending.promise;
    const { page, binding } = mountPage('elders', () => result);
    const earlier = page.onShow();
    result = { data: [], page: 1, has_more: false };
    await advance(page);
    pending.reject(Object.assign(new Error('unauthorized'), { statusCode: 401 }));
    await earlier;
    assert.equal(binding.token, 'test-token');
    assert.deepEqual(binding.redirects, []);
  });
}

test('老人列表当前请求的 401 清除对应凭证并返回绑定页', async () => {
  const { page, binding } = mountPage('elders', () => { throw Object.assign(new Error('unauthorized'), { statusCode: 401 }); });
  await page.onShow();
  assert.equal(binding.token, '');
  assert.deepEqual(binding.redirects, ['/pages/bind-token/index']);
});

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '../miniprogram');
const BASE = Date.parse('2026-06-12T15:58:00Z'); // 北京时间 23:58，故意跨日。
const MINUTE = 60000;
const iso = (offset) => new Date(BASE + offset * MINUTE).toISOString().replace('.000Z', '.000000+00:00');
const credits = ['甲机构', 'https://example.invalid/source', '完整说明一\n完整说明二', '甲机构'];
const weather = {
  forecast_date: '2026-06-12', weather_available: true, is_mock: false,
  updated_at: iso(-1), expires_at: iso(2), temperature_max: 18, temperature_min: 0, trigger: 'cold',
};

function alert(id, changes = {}) {
  return {
    id, message_type: 'alert', phase: 'active', title: '同名预警', type: '大风', level: '蓝色',
    sender: '发布机构', text: '原文', instruction: '请看原文', issued_time: iso(-3),
    start_time: iso(-2), onset_time: iso(-4), end_time: iso(4), supersedes: [], ...changes,
  };
}

function data(changes = {}) {
  return {
    location: { query: '都昌县参考点' }, checked_at: iso(0), expires_at: iso(10), attributions: credits,
    status: 'active', warnings: [alert('a')], changes: [], weather, ...changes,
  };
}

function response(payload, offset = 0) {
  return { success: true, data: payload, served_at: iso(offset) };
}

function deferred() {
  let finish, fail;
  const promise = new Promise((resolve, reject) => { finish = resolve; fail = reject; });
  return { promise, finish, fail };
}

function runtime(name, queue) {
  let page, now = BASE, sequence = 0, token = 'fixture';
  const timers = new Map(), calls = [], actions = [];
  class DeviceDate extends Date {
    static now() { return now; }
  }
  const context = {
    Date: DeviceDate,
    setTimeout(fn, delay) {
      assert.ok(delay > 0 && Number.isFinite(delay));
      const id = ++sequence;
      timers.set(id, { at: now + delay, fn });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    Page(value) { page = value; },
    wx: {
      getStorageSync: () => token,
      removeStorageSync: () => { token = ''; },
      reLaunch: ({ url }) => actions.push(url),
      showToast: ({ title }) => actions.push(title),
      showModal: ({ content, complete }) => { actions.push(content); complete(); },
      setClipboardData(options) { actions.push(options.data); options.success(); },
      request(options) {
        const url = new URL(options.url);
        assert.equal(url.hostname, 'example.invalid');
        calls.push({ path: url.pathname + url.search, body: options.data, header: options.header });
        const reply = queue.shift();
        assert.ok(reply);
        Promise.resolve(reply).then(
          body => options.success({ statusCode: body.unauthorized ? 401 : 200, data: body }),
          e => options.fail(e)
        );
      },
    },
  };
  function run(file, get) {
    const module = { exports: {} };
    vm.runInNewContext(fs.readFileSync(path.join(ROOT, file), 'utf8'), { ...context, module, require: get });
    return module.exports;
  }
  const request = run('utils/request.js', () => ({ API_BASE_URL: 'https://example.invalid' }));
  const clock = run('pages/alerts/snapshot.js');
  run('pages/' + name + '/index.js', file => file === '../../utils/request' ? request
    : file === '../../utils/pendingBadge' ? { refreshPendingBadge: () => actions.push('badge') } : clock);
  page.setData = values => Object.assign(page.data, values);
  const advance = (ms, runTimers = true) => {
    now += ms;
    if (runTimers) {
      for (const [id, timer] of [...timers]) {
        if (now < timer.at) continue;
        timers.delete(id);
        timer.fn();
      }
    }
  };
  return { page, calls, actions, advance, timers, changeToken(t) { token = t; } };
}

test('发布、生效、预计发生和到期各自显示，跨日分开移除日预报、撤销及预警', async () => {
  const first = alert('a', { message_type: 'update', supersedes: ['original'] });
  const soon = alert('b', { start_time: iso(1), end_time: iso(5), onset_time: '', phase: 'upcoming' });
  const cancel = alert('c', { phase: 'cancelled', message_type: 'cancel', end_time: iso(3), supersedes: ['x'] });
  const { page, advance, calls, timers } = runtime('alerts', [response(data({ warnings: [first, soon], changes: [cancel] }))]);
  await page.onLoad({ pair_id: '1' });
  page.onShow();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/mp/api/v1/alerts?snapshot=v1&pair_id=1');
  assert.equal(calls[0].header.Authorization, 'Bearer fixture');
  const view = page.data;
  assert.equal(view.status, 'active');
  assert.equal(view.checked, '2026-06-12 23:58:00');
  assert.equal(view.expires, '2026-06-13 00:08:00');
  assert.equal(view.active.length, 1);
  assert.equal(view.active[0].issued, '2026-06-12 23:55:00');
  assert.equal(view.active[0].start, '2026-06-12 23:56:00');
  assert.equal(view.active[0].onset, '2026-06-12 23:54:00');
  assert.equal(view.active[0].end, '2026-06-13 00:02:00');
  assert.equal(view.active[0].sender, '发布机构');
  assert.equal(view.active[0].instruction, '请看原文');
  assert.equal(view.active[0].revised, true);
  assert.equal(view.upcoming[0].id, 'b');
  assert.equal(view.upcoming[0].onset, '');
  assert.equal(view.changes[0].id, 'c');
  assert.equal(view.forecast.low, 0);
  assert.deepEqual(Array.from(view.attributions, x => x.text), credits);
  assert.deepEqual(Array.from(view.attributions, x => x.position), [0, 1, 2, 3]);
  advance(MINUTE - 1);
  assert.equal(view.upcoming.length, 1);
  advance(1);
  assert.equal(view.active.length, 2);
  assert.equal(view.upcoming.length, 0);
  advance(MINUTE);
  assert.equal(view.forecast, null);
  advance(MINUTE);
  assert.equal(view.changes.length, 0);
  advance(MINUTE);
  assert.equal(view.active.length, 1);
  assert.equal(view.active[0].id, 'b');
  advance(MINUTE);
  assert.equal(view.status, 'ended');
  assert.equal(view.active.length, 0);
  advance(5 * MINUTE);
  assert.equal(view.status, 'unavailable');
  assert.match(view.headline, /过时/);
  assert.equal(timers.size, 0);
});

test('未来才生效的撤销不能显示为已结束，仍保留独立可用的日预报', async () => {
  const next = alert('update-later', {
    message_type: 'cancel', phase: 'cancelled', start_time: iso(1), supersedes: ['previous'],
  });
  const { page } = runtime('alerts', [
    response(data({ status: 'ended', warnings: [], changes: [next] })),
    response(data({ status: 'ended', warnings: [], changes: [{ ...next, start_time: iso(0) }] })),
  ]);
  await page.onLoad({ pair_id: '2' });
  assert.equal(page.data.status, 'unavailable');
  assert.equal(page.data.changes.length, 0);
  assert.equal(page.data.forecast.low, 0);
  await page.refresh();
  assert.equal(page.data.status, 'ended');
  assert.equal(page.data.changes.length, 1);
});

test('只接受当前明确空结果。预警撤销、时效不足和断网各自显示', async () => {
  const cancel = alert('x', { message_type: 'cancel', phase: 'cancelled', supersedes: ['z'] });
  const replies = [
    response(data({ status: 'empty', warnings: [] })),
    response(data({ status: 'ended', warnings: [], changes: [cancel] })),
    response(data({ status: 'unavailable', checked_at: null, expires_at: null, warnings: [] })),
    response(data({ status: 'empty', warnings: [], expires_at: iso(0) })),
    response(data({ status: 'empty', warnings: [], changes: [cancel] })),
    response(data({ status: 'active', warnings: [] })),
    response(data({ status: 'empty', warnings: [], checked_at: '2026-02-30T15:00:00Z' })),
    response(data({ status: 'empty', warnings: [], checked_at: '2026-06-12T15:55:00' })),
    response(data({ status: 'active', warnings: [cancel] })),
    response({ warnings: [] }),
  ];
  const { page } = runtime('alerts', replies);
  await page.onLoad({ pair_id: '2' });
  assert.equal(page.data.status, 'empty');
  assert.match(page.data.headline, /本次查询/);
  await page.refresh();
  assert.equal(page.data.status, 'ended');
  assert.match(page.data.headline, /撤销/);
  await page.refresh();
  assert.equal(page.data.status, 'unavailable');
  assert.equal(page.data.forecast.low, 0);
  while (replies.length) {
    await page.refresh();
    assert.equal(page.data.status, 'unavailable');
    assert.equal(page.data.active.length, 0);
    assert.doesNotMatch(page.data.headline, /本次查询未返回/);
  }
  replies.push(Promise.reject(new Error('offline')));
  await page.refresh();
  assert.match(page.data.headline, /失败/);
  assert.equal(page.data.forecast, null);
});

test('较旧请求晚到、旧缓存后到、切换令牌、回到前台均不会恢复旧预警', async () => {
  const slow = deferred();
  const fresh = response(data({ status: 'ended', warnings: [] }));
  const old = response(data({ checked_at: iso(-2) }));
  const { page, timers, calls, changeToken, actions } = runtime('alerts', [slow.promise, fresh, old, fresh, { unauthorized: true }]);
  const loading = page.onLoad({ pair_id: '22' });
  await page.refresh();
  slow.finish(response(data()));
  await loading;
  assert.equal(page.data.status, 'ended');
  assert.equal(page.data.active.length, 0);
  await page.refresh();
  assert.equal(page.data.status, 'unavailable');
  assert.match(page.data.headline, /较早/);
  page.onHide();
  assert.equal(timers.size, 0);
  await page.onShow();
  assert.equal(page.data.status, 'ended');
  assert.equal(calls.length, 4);
  const unauthorized = page.refresh();
  changeToken('new-token');
  await unauthorized;
  assert.equal(actions.length, 0);
  assert.equal(page.data.active.length, 0);
  page.onUnload();
  assert.equal(timers.size, 0);
});

test('查不到时仍记录回复时间，后到的较早缓存不能恢复之前的预警', async () => {
  const missing = data({ status: 'unavailable', warnings: [], checked_at: null, expires_at: null });
  const { page, advance } = runtime('alerts', [response(data()), response(missing, 1), response(data())]);
  await page.onLoad({ pair_id: '1' });
  advance(MINUTE);
  await page.refresh();
  assert.equal(page.data.status, 'unavailable');
  await page.refresh();
  assert.match(page.data.headline, /较早/);
  assert.equal(page.data.active.length, 0);
  assert.equal(page.data.forecast, null);
});

test('延迟传输期间到期不展示，隐藏后到达的结果不触碰页面', async () => {
  const late = deferred(), hidden = deferred();
  const { page, advance, timers } = runtime('alerts', [late.promise, hidden.promise]);
  const one = page.onLoad({ pair_id: '3' });
  advance(11 * MINUTE);
  late.finish(response(data()));
  await one;
  assert.equal(page.data.status, 'unavailable');
  assert.equal(page.data.active.length, 0);
  const two = page.refresh();
  page.onHide();
  hidden.finish(response(data({ status: 'empty', warnings: [] })));
  await two;
  assert.equal(page.data.status, 'unavailable');
  assert.equal(timers.size, 0);
});

test('无效编号不发请求，无效令牌只回到绑定页', async () => {
  for (const id of ['0', '1x', '1.1', '9223372036854775808', '-1']) {
    const { page, calls, actions } = runtime('alerts', []);
    await page.onLoad({ pair_id: id });
    assert.equal(actions.at(-1), '/pages/elders/index');
    assert.equal(calls.length, 0);
    assert.equal(page.data.status, 'unavailable');
  }
  const { page, calls, actions } = runtime('alerts', [{ unauthorized: true }]);
  await page.onLoad({ pair_id: '1' });
  assert.equal(calls.length, 1);
  assert.equal(actions[0], '/pages/bind-token/index');
});

function family(daily) {
  return response([{ pair_id: 1, location_query: '私有地点', community_code: '私有社区',
    member: { name: '私有姓名', relation: '妈妈', chronic_diseases: ['私有病史'] }, today: daily }]);
}

test('翻页前更换绑定，不合并两个账号的页面', async () => {
  const first = { ...family(weather), page: 1, has_more: true };
  const next = { ...response([{ pair_id: 2, member: { name: '新绑定' }, today: {} }]), page: 1 };
  const { page, calls, changeToken } = runtime('elders', [first, next]);
  await page.onShow();
  changeToken('second');
  await page.loadMore();
  assert.equal(calls[1].path, '/mp/api/v1/elders?view=summary&page=1');
  assert.equal(calls[1].header.Authorization, 'Bearer second');
  assert.equal(page.data.elders.length, 1);
  assert.equal(page.data.elders[0].name, '新绑定');
  assert.equal(page.data.forecast, null);
});

test('家人列表和话术使用同一参考点，保留 0°C 并在午夜清除', async () => {
  const list = runtime('elders', [family(weather)]);
  await list.page.onShow();
  assert.equal(list.page.data.forecast.low, 0);
  assert.equal(list.actions[0], 'badge');
  assert.doesNotMatch(JSON.stringify(list.page.data), /私有地点|私有社区|私有病史/);
  const draft = runtime('template', [family(weather)]);
  await draft.page.onLoad({ pair_id: '1' });
  assert.match(draft.page.data.message, /最低 0°C/);
  assert.match(draft.page.data.message, /QWeather/);
  assert.doesNotMatch(draft.page.data.message, /寒潮|私有/);
  for (const session of [list, draft]) {
    session.advance(2 * MINUTE);
    assert.equal(session.page.data.forecast, null);
  }
  assert.doesNotMatch(draft.page.data.message, /°C/);
  assert.match(draft.page.data.message, /还没核实/);
});

test('即使计时器延迟，复制前也不能带出昨天的高温', async () => {
  const warm = { ...weather, temperature_max: 36, temperature_min: 22, trigger: 'heat' };
  const { page, advance, actions, calls } = runtime('template', [family(warm), family({})]);
  await page.onLoad({ pair_id: '1' });
  assert.match(page.data.message, /最高 36°C/);
  advance(3 * MINUTE, false);
  await page.copyMessage();
  assert.equal(calls.length, 2);
  assert.deepEqual(actions, ['请核对最新内容再复制']);
  assert.doesNotMatch(page.data.message, /°C/);
});

test('模板按授权复制到本地替身，事件只有闭合标记', async () => {
  const { page, actions, calls } = runtime('template', [family(weather), response({})]);
  await page.onLoad({ pair_id: '1' });
  await page.copyMessage();
  assert.match(actions[0], /都昌县参考点/);
  assert.doesNotMatch(actions[0], /私有/);
  assert.equal(calls[1].path, '/mp/api/v1/events');
  assert.equal(JSON.stringify(calls[1].body.meta), '{"script_version":"v2","messenger_role":"unknown","channel":"clipboard","scenario":"cold"}');
});

test('同日冷热都达参考线，三处页面及复制记录均保留两项', async () => {
  const both = { ...weather, temperature_max: 35, temperature_min: 5, trigger: null, triggers: ['heat', 'cold'] };
  const alerts = runtime('alerts', [response(data({ weather: both }))]);
  const list = runtime('elders', [family(both)]);
  const draft = runtime('template', [family(both), response({})]);
  await alerts.page.onLoad({ pair_id: '1' });
  await list.page.onShow();
  await draft.page.onLoad({ pair_id: '1' });
  for (const session of [alerts, list, draft]) {
    assert.equal(session.page.data.forecast.heat, true);
    assert.equal(session.page.data.forecast.cold, true);
  }
  await draft.page.copyMessage();
  assert.match(draft.actions[0], /很热/);
  assert.match(draft.actions[0], /比较冷/);
  assert.equal(JSON.stringify(draft.calls[1].body.meta), '{"script_version":"v2","messenger_role":"unknown","channel":"clipboard","scenario":"heat_cold"}');
});

test('高温、未达参考线和未核实话术都只记录约定枚举', async () => {
  for (const [daily, expected] of [
    [{ ...weather, temperature_max: 35, temperature_min: 26 }, 'heat'],
    [{ ...weather, temperature_max: 34, temperature_min: 26 }, 'routine'],
    [{ weather_available: false }, 'unavailable'],
  ]) {
    const draft = runtime('template', [family(daily), response({})]);
    await draft.page.onLoad({ pair_id: '1' });
    await draft.page.copyMessage();
    assert.deepEqual(JSON.parse(JSON.stringify(draft.calls[1].body.meta)), {
      script_version: 'v2', messenger_role: 'unknown', channel: 'clipboard', scenario: expected,
    });
  }
});

test('预警模板按标识符区分同名事件，正文与署名均使用普通文本', () => {
  const wxml = fs.readFileSync(path.join(ROOT, 'pages/alerts/index.wxml'), 'utf8');
  assert.match(wxml, /QWeather/);
  assert.match(wxml, /attributions/);
  assert.match(wxml, /item.sender/);
  assert.equal((wxml.match(/wx:key="id"/g) || []).length, 3);
  assert.doesNotMatch(wxml, /rich-text|location\.query|暂无官方预警/);
});

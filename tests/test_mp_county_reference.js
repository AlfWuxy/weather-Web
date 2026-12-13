// 仅使用合成报文和内存计时器，检查跨页有效期、地点选择与重新绑定。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../miniprogram/pages');
const base = Date.parse('2026-08-01T15:40:00Z'); // 北京时间 23:40
const minute = 60000;
const iso = n => new Date(base + n * minute).toISOString();
const weather = {
  weather_available: true, is_mock: false, forecast_date: '2026-08-01',
  temperature_min: 0, temperature_max: 35, updated_at: iso(-10), expires_at: iso(20),
};
const outside = { weather_available: false };
const row = (id, today) => ({ pair_id: id, member: { name: '家人' + id }, today });
const result = (data, page = 1, offset = page - 1, hasMore = true) =>
  ({ data, page, has_more: hasMore, served_at: iso(offset) });
const town = '都昌县周溪镇（县级参考）';
const off = '暂不使用都昌县参考';

function run(pageName, queue) {
  let page, token = 'fixture-a', now = base, seq = 0;
  const actions = [], calls = [], timers = new Map();
  class DeviceTime extends Date { static now() { return now; } }
  const context = {
    Date: DeviceTime,
    Page: controller => { page = controller; },
    wx: {
      getStorageSync: () => token,
      reLaunch: ({ url }) => actions.push(url),
      showToast: ({ title }) => actions.push(title),
      showModal: ({ content, complete }) => { actions.push(content); complete(); },
      navigateBack: () => actions.push('back'),
    },
    setTimeout(fn, ms) {
      assert.ok(Number.isFinite(ms) && ms > 0);
      timers.set(++seq, { fn, at: now + ms });
      return seq;
    },
    clearTimeout(id) { timers.delete(id); },
  };
  const module = { exports: {} };
  const code = name => fs.readFileSync(path.join(root, name), 'utf8');
  vm.runInNewContext(code('alerts/snapshot.js'), { ...context, module });
  const mock = {
    async api(params) {
      calls.push(params);
      assert.ok(queue.length);
      const reply = await queue.shift();
      if (reply instanceof Error) throw reply;
      return params.includeMeta ? reply : reply.data;
    },
    isUnauthorizedError: () => false,
    refreshPendingBadge: () => {},
  };
  vm.runInNewContext(code(pageName + '/index.js'), { ...context, require(name) {
    return name === '../alerts/snapshot' ? module.exports : mock;
  } });
  page.setData = data => Object.assign(page.data, data);
  return {
    page, actions, calls, timers,
    rebind() { token = 'fixture-b'; },
    tick(n, runTimers = true) {
      now += n * minute;
      if (runTimers) {
        for (const [key, value] of [...timers]) {
          if (now >= value.at) { timers.delete(key); value.fn(); }
        }
      }
    },
  };
}

test('忽略列表第一行的县外状态，保留县点零度，最新订正按时标选择', async () => {
  for (const reverse of [true, false]) {
    const rows = [row(1, outside), row(2, weather), row(3, { ...weather, updated_at: iso(-12), temperature_max: 31 })];
    if (reverse) rows.reverse();
    const { page } = run('elders', [result(rows)]);
    await page.onShow();
    assert.equal(page.data.forecast.low, 0);
    assert.equal(page.data.forecast.high, 35);
    assert.equal(page.data.forecast.cold, true);
    assert.equal(page.data.forecast.heat, true);
    for (const item of page.data.elders) assert.deepEqual(Object.keys(item).sort(), ['name', 'pair_id', 'relation']);
  }
});

test('仅县外后页不会抹掉县点，重复同版也不能延长原截止时间', async () => {
  const { page, tick, timers } = run('elders', [
    result([row(1, { ...weather, expires_at: iso(4) })]),
    result([row(2, outside)], 2), result([row(3, weather)], 3),
  ]);
  await page.onShow();
  tick(1);
  await page.loadMore();
  assert.equal(page.data.forecast.remaining, minute * 3);
  tick(1);
  await page.loadMore();
  assert.equal(page.data.forecast.remaining, minute * 2);
  assert.equal(timers.size, 1);
  tick(2);
  assert.equal(page.data.forecast, null);
});

test('同刻两套温度冲突，后页的旧版本不能恢复，更新后可以再显示', async () => {
  const conflict = { ...weather, temperature_min: -1 };
  const { page, tick } = run('elders', [
    result([row(1, weather)]), result([row(2, conflict)], 2),
    result([row(3, { ...weather, updated_at: iso(-11) })], 3),
    result([row(4, { ...weather, updated_at: iso(3), temperature_max: 29 })], 4),
  ]);
  await page.onShow();
  for (let i = 0; i < 2; i += 1) {
    tick(1);
    await page.loadMore();
    assert.equal(page.data.forecast, null);
  }
  tick(1);
  await page.loadMore();
  assert.equal(page.data.forecast.high, 29);
});

test('跨午夜、计时器延迟、服务端时刻缺失与页码不符均不沿用日卡', async () => {
  for (const [change, n] of [
    [result([row(2, outside)], 2, 21), 21],
    [result([row(2, outside)], 2, 21), 1],
    [{ ...result([row(2, weather)], 2), served_at: 'unknown' }, 1],
    [result([row(2, weather)], 1), 1],
    [result([row(2, { ...weather, source: 'other' })], 2), 1],
    [result([row(2, { ...weather, scope: 'out_of_scope' })], 2), 1],
    [result([row(2, { ...weather, is_mock: true })], 2), 1],
    [result([row(2, { ...weather, updated_at: iso(2) })], 2), 1],
  ]) {
    const { page, tick, timers } = run('elders', [result([row(1, weather)]), change]);
    await page.onShow();
    tick(n, false);
    await page.loadMore();
    assert.equal(page.data.forecast, null);
    assert.equal(timers.size, 0);
  }
});

test('绑定更换和页面隐藏均撤下旧天气和列表，已发出的响应不能写回', async () => {
  for (const op of ['rebind', 'hide']) {
    let deliver;
    const late = new Promise(resolve => { deliver = resolve; });
    const { page, rebind, timers } = run('elders', [result([row(1, weather)]), late]);
    await page.onShow();
    const response = page.loadMore();
    if (op === 'rebind') rebind(); else page.onHide();
    deliver(result([row(2, weather)], 2));
    await response;
    assert.equal(page.data.forecast, null);
    assert.equal(page.data.elders.length, 0);
    assert.equal(timers.size, 0);
  }
});

const select = (page, index) => page.onReference({ detail: { value: index } });
test('新增无默认地点，封闭选择只写完整参考范围，不改变推送设置', async () => {
  const { page, calls } = run('elder-edit', [result({})]);
  await page.onLoad({ mode: 'create' });
  assert.equal(page.data.referenceIndex, 0);
  assert.equal(page.data.referenceOptions.length, 27);
  page.onName({ detail: { value: '家人' } });
  for (const x of ['', 0, true, '3.5', '3x', [], -1, 27, '周溪镇']) {
    select(page, x);
    await page.onSave();
    assert.equal(calls.length, 0);
  }
  select(page, String(page.data.referenceOptions.indexOf(town)));
  await page.onSave();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].method, 'POST');
  assert.equal(calls[0].data.location_query, town);
  assert.ok(!('push_enabled' in calls[0].data));
});

test('旧记录保留，不回显或回填地点，只有明确切换才保存新选择', async () => {
  for (const choice of [null, town, off]) {
    const record = { pair_id: 35, location_query: '模拟旧地址', community_code: '都昌县',
      member: { chronic_diseases: ['高血压'] } };
    const { page, calls } = run('elder-edit', [result([record]), result({})]);
    await page.onLoad({ pair_id: '35' });
    assert.equal(calls[0].path, '/mp/api/v1/elders?pair_id=35');
    assert.equal(page.data.referenceOptions[0], '保留原记录');
    assert.equal(page.data.referenceIndex, 0);
    if (choice) select(page, page.data.referenceOptions.indexOf(choice));
    await page.onSave();
    assert.equal(calls[1].method, 'PATCH');
    assert.equal(calls[1].data.location_query, choice || undefined);
    assert.equal(calls[1].data.chronic_diseases[0], '高血压');
    assert.doesNotMatch(JSON.stringify([page.data, calls]), /模拟旧地址|push_enabled/);
  }
});

test('编辑页读取期间或保存前更换账号，旧资料清空且无写请求', async () => {
  for (const duringLoad of [true, false]) {
    const record = { pair_id: 9, location_query: town, community_code: town, member: { chronic_diseases: ['高血压'] } };
    const { page, calls, rebind } = run('elder-edit', [result([record])]);
    const loading = page.onLoad({ pair_id: '9' });
    if (duringLoad) rebind();
    await loading;
    if (!duringLoad) {
      assert.equal(page.data.referenceOptions[0], '保留' + town);
      select(page, 1);
      rebind();
    }
    await page.onSave();
    assert.equal(calls.length, 1);
    assert.equal(page.data.ready, false);
    assert.equal(page.data.chronicText, '');
    assert.equal(page.data.pairId, null);
  }
});

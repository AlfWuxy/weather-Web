// 浏览器计时、缓存恢复和午夜边界回归。使用合成 DOM，不发起请求。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/js/official-alerts.js'), 'utf8');
const baseline = Date.parse('2026-07-12T23:59:00+08:00');
const iso = ms => new Date(baseline + ms).toISOString();

function load({ hasLive = true, loadMs = 0, expires = 200000, checked = -100, items = [] } = {}) {
  const timers = new Map();
  const listeners = {};
  const live = { hidden: false };
  const stale = { hidden: true };
  const history = { hidden: false };
  const weather = { hidden: false };
  const expired = { hidden: true, dataset: { weatherUntil: iso(60000) } };
  const rows = items.map(([phase, start, end]) => ({
    dataset: { phase, start: iso(start), end: iso(end) },
    hidden: false, caption: { textContent: '' },
    querySelector() { return this.caption; },
  }));
  const panel = {
    dataset: { served: iso(0), checked: iso(checked), expires: iso(expires) },
    querySelector: selector => !hasLive ? null : selector === '[data-official-live]' ? live : stale,
    querySelectorAll: () => rows,
  };
  let elapsed = 0, wall = 0, id = 0;
  const on = (event, fn) => { listeners[event] = fn; };
  class Wall extends Date {
    static now() { return baseline - 346000000 + wall; }
  }
  const context = {
    document: {
      querySelector: s => s === '[data-official-panel]' ? panel : s === '[data-weather-expired]' ? expired : history,
      querySelectorAll: () => [weather], addEventListener: on,
    },
    Date: Wall,
    window: { addEventListener: on },
    performance: { now: () => elapsed + loadMs },
    setTimeout(fn, delay) {
      assert.ok(Number.isFinite(delay) && delay > 0);
      timers.set(++id, { fn, delay });
      return id;
    },
    clearTimeout(key) { timers.delete(key); },
  };
  vm.runInNewContext(source, context);
  return {
    rows, history, live, stale, timers, weather, expired,
    tick(ms, device = ms) {
      elapsed = ms;
      wall = device;
      listeners.visibilitychange({});
    },
    restore() { listeners.pageshow({ persisted: true }); },
  };
}

test('同页各预警独立到期，早到或迟到的消息互不抹除', () => {
  const page = load({ items: [['active', -40, 1200], ['upcoming', 800, 4500], ['cancelled', -10, 900]] });
  assert.equal(page.timers.size, 1);
  assert.equal(Array.from(page.timers.values())[0].delay, 800);
  page.tick(799);
  assert.equal(page.rows[1].dataset.phase, 'upcoming');
  page.tick(800);
  assert.equal(page.rows[1].dataset.phase, 'active');
  assert.match(page.rows[1].caption.textContent, /重新核对/);
  page.tick(900);
  assert.equal(page.rows[2].hidden, true);
  page.tick(1200);
  assert.equal(page.rows[0].hidden, true);
  assert.equal(page.rows[1].hidden, false);
  assert.equal(page.live.hidden, false);
  page.tick(4500);
  assert.equal(page.live.hidden, true);
  assert.equal(page.stale.hidden, false);
});

test('导航和休眠时间计入最早失效，设备时钟前跳不提前宣称生效', () => {
  const page = load({ loadMs: 1500, items: [['active', -20, 1500], ['upcoming', 5000, 15000]] });
  assert.equal(page.rows[0].hidden, true);
  page.tick(500, 5500);
  assert.equal(page.rows[1].dataset.phase, 'upcoming');
  page.tick(501, 19000);
  assert.equal(page.live.hidden, true);
  page.tick(502, 0);
  assert.equal(page.live.hidden, true);
});

test('午夜移除当日提醒历史，跨日仍有效的预警按自身时限保留', () => {
  const page = load({ items: [['active', -20, 90000]] });
  page.tick(59999);
  assert.equal(page.history.hidden, false);
  page.tick(60000);
  assert.equal(page.history.hidden, true);
  assert.equal(page.weather.hidden, true);
  assert.equal(page.expired.hidden, false);
  assert.equal(page.live.hidden, false);
  page.tick(90000);
  assert.equal(page.live.hidden, true);
  const missing = load({ hasLive: false });
  missing.tick(60000);
  assert.equal(missing.history.hidden, true);
});

test('旧页面恢复时不重新显示已撤销消息或之前的查询空结果', () => {
  for (const items of [[], [['active', -20, 90000]]]) {
    const page = load({ items });
    page.restore();
    assert.equal(page.live.hidden, true);
    assert.equal(page.stale.hidden, false);
    assert.equal(page.history.hidden, true);
    assert.equal(page.timers.size, 0);
  }
});

test('查询失败、来自未来和超出最大缓存期均应提示重查', () => {
  for (const config of [{ expires: 0 }, { checked: 1 }, { expires: 1200001 }]) {
    const page = load(config);
    assert.equal(page.stale.hidden, false);
    assert.equal(page.live.hidden, true);
  }
});

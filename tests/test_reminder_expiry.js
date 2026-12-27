// 用独立的服务器时钟、浏览器计时器和剪贴板替身检查跨日与复制失败。
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = readFileSync(path.join(__dirname, '../static/js/clipboard.js'), 'utf8');

function setup({until = 2000, tick = 50, write, legacy = false} = {}) {
  const copies = [];
  const timers = new Map();
  const events = {};
  let wall = 290000;
  let serial = 0;
  const source = {
    value: '请直接联系家人。',
    dataset: {weatherText: '今天最高 36°C。', serverMs: '1000', untilMs: String(until),
      neutralLabel: '复制短码和说明', reminderButton: 'button', reminderNotice: 'notice', untilLabel: '7月8日 10:00'},
    addEventListener(name, fn) { events['source:' + name] = fn; },
    select() { this.selected = true; }, focus() { this.focused = true; }
  };
  const button = {
    innerHTML: '复制短码和说明',
    classList: {toggle() {}, remove() {}},
    dataset: {copyTarget: 'source', copyStatus: 'status', copySuccess: '已复制。请自己发给家人。'},
    addEventListener(name, fn) { events['button:' + name] = fn; }
  };
  const status = {}, notice = {};
  const document = {
    querySelectorAll: () => [source],
    getElementById: id => ({source, status, notice, button})[id],
    addEventListener(name, fn) { events[name] = fn; },
    createElement: () => ({style: {}, focus() {}, setAttribute() {}, select() {}, remove() {}}),
    body: {appendChild() {}}, execCommand() { return legacy; }
  };
  const window = {
    performance: {now: () => tick, getEntriesByType: () => [{requestStart: 10}]},
    setTimeout(fn) { timers.set(++serial, fn); return serial; },
    clearTimeout(id) { timers.delete(id); },
    addEventListener(name, fn) { events[name] = fn; }
  };
  const navigator = {clipboard: {writeText: write || (async text => copies.push(text))}};
  vm.runInNewContext(script, {window, navigator, document, Date: {now: () => wall}});
  return {
    source, notice, status, button, events, copies, timers,
    advance(monotonic, wallClock) { tick += monotonic; wall += wallClock; },
    click() { return events.click({target: {closest: () => button}}); }
  };
}

test('未过期时只报告复制，提醒手动发送', async () => {
  const p = setup();
  assert.match(p.notice.textContent, /7月8日 10:00/);
  assert.equal(p.button.textContent, '复制提醒的话');
  await p.click();
  assert.deepEqual(p.copies, ['今天最高 36°C。']);
  assert.equal(p.status.textContent, '已复制。请自己发给家人。');
});

test('加载过慢、缺失或过期时间不读天气正文', async () => {
  for (const options of [{tick: 1010}, {until: null}, {until: '未知'}, {until: 1000}]) {
    const p = setup(options);
    assert.equal(p.source.dataset.weatherText, undefined);
    await p.click();
    assert.deepEqual(p.copies, ['请直接联系家人。']);
    assert.match(p.notice.textContent, /过期/);
  }
});

test('设备时间回拨和页面休眠不能延长有效期，手动选择也只能复制更新后的原文', async () => {
  const p = setup();
  p.advance(460, -6000);
  p.events.visibilitychange();
  assert.match(p.source.value, /36°C/);
  p.advance(0, 500);
  const event = {preventDefault() { this.prevented = true; },
    clipboardData: {setData: (format, message) => p.copies.push([format, message])}};
  p.events['source:copy'](event);
  p.events.pageshow();
  assert.equal(event.prevented, true);
  assert.deepEqual(p.copies, [['text/plain', '请直接联系家人。']]);
  assert.equal(p.button.textContent, '复制短码和说明');
  assert.equal(p.source.defaultValue, p.source.value);
  assert.equal(p.button.dataset.alertKind, '');
  assert.equal(p.timers.size, 0);
});

test('切到后台后直接点击，先更新正文再复制', async () => {
  const p = setup();
  p.advance(0, 1200);
  await p.click();
  assert.deepEqual(p.copies, ['请直接联系家人。']);
  assert.match(p.notice.textContent, /过期/);
});

test('写入回执迟到且天气已过期，请用户重新复制，不还原旧按钮', async () => {
  let complete;
  const p = setup({write: () => new Promise(resolve => {complete = resolve;})});
  const pending = p.click();
  p.advance(1010, 1010);
  complete();
  await pending;
  assert.match(p.status.textContent, /别发送刚才的内容/);
  assert.equal(p.source.value, '请直接联系家人。');
  for (const fn of Array.from(p.timers.values())) fn();
  assert.equal(p.button.textContent, '复制短码和说明');
});

test('剪贴板两种途径都拒绝时焦点留在原文并明确报告失败', async () => {
  const p = setup({write: async () => {throw new Error('denied');}});
  await p.click();
  assert.equal(p.source.focused, true);
  assert.equal(p.source.selected, true);
  assert.match(p.status.textContent, /没复制成功/);
  assert.doesNotMatch(p.status.textContent, /已复制/);
});

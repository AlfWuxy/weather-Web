/* 用独立时钟模拟跨日、后台暂停及浏览器缓存返回，不依赖设备所在时区。 */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const code = fs.readFileSync(require.resolve('../static/js/forecast-week-expiry.js'), 'utf8');
const open = '2024-12-31T23:58:00.000+08:00';
const end = '2025-01-01T00:00:00.000+08:00';

function simulated({checkedAt = open, expiresAt = end, start = open} = {}) {
    let wall = Date.parse(start), elapsed = 0, serial = 0;
    const panel = {hidden: true, text: '七日卡、图表和出行说明', replaceChildren() { this.text = ''; }};
    const notice = {hidden: false, textContent: '待核实'};
    const root = {
        dataset: {checkedAt, expiresAt},
        querySelector(q) {
            return {'[data-week-body]': panel, '[data-week-status]': notice}[q];
        },
    };
    const timers = new Map();
    const win = new EventTarget(), doc = new EventTarget();
    win.setTimeout = (handler, delay) => {
        timers.set(++serial, {handler, delay});
        return serial;
    };
    win.clearTimeout = id => timers.delete(id);
    doc.querySelectorAll = q => q === '[data-forecast-week]' ? [root] : [];
    vm.runInNewContext(code, {
        window: win, document: doc, Date: class extends Date { static now() { return wall; } },
        performance: {now() { return elapsed; }},
    });
    return {
        panel, notice, timers,
        advance(wallDelta, tickDelta = wallDelta) { wall += wallDelta; elapsed += tickDelta; },
        emit(type) {
            const target = ['click', 'visibilitychange'].includes(type) ? doc : win;
            target.dispatchEvent(Object.assign(new Event(type), {persisted: true}));
        },
        timer() {
            assert.equal(timers.size, 1);
            const [timer] = timers.values();
            assert.ok(timer.delay > 0 && timer.delay <= 60000);
            wall += timer.delay;
            elapsed += timer.delay;
            timer.handler();
        },
    };
}

function active(page) {
    assert.equal(page.panel.hidden, false);
    assert.equal(page.notice.hidden, true);
    assert.equal(page.timers.size, 1);
    assert.match(page.panel.text, /图表/);
}

function expired(page) {
    assert.equal(page.panel.hidden, true);
    assert.equal(page.panel.text, '');
    assert.equal(page.notice.hidden, false);
    assert.match(page.notice.textContent, /重新查看七日天气/);
    assert.equal(page.timers.size, 0);
}

test('午夜到点即撤下整批，再调早时钟也不恢复', () => {
    const p = simulated();
    active(p);
    p.timer();
    active(p);
    p.timer();
    expired(p);
    p.advance(-60000, 0);
    p.emit('pageshow');
    expired(p);
});

test('同一天更早的有效期在毫秒界限生效', () => {
    const p = simulated({expiresAt:'2024-12-31T23:58:12.345+08:00'});
    p.advance(12344);
    p.emit('click');
    active(p);
    assert.equal([...p.timers.values()][0].delay, 1);
    p.timer();
    expired(p);
});

test('定时器被后台挂起时，切回页面、按小时按钮或窗口恢复都先检查', () => {
    for (const kind of ['visibilitychange', 'click', 'focus', 'pageshow']) {
        const p = simulated();
        p.advance(120000, 0);
        p.emit(kind);
        expired(p);
    }
});

test('从前进后退缓存恢复时，只能恢复还在期限内的资料', () => {
    const p = simulated();
    p.emit('pagehide');
    p.emit('visibilitychange');
    p.emit('focus');
    assert.equal(p.panel.hidden, true);
    assert.equal(p.timers.size, 0);
    p.advance(20000);
    p.emit('pageshow');
    active(p);
    p.emit('pagehide');
    p.emit('visibilitychange');
    assert.equal(p.panel.hidden, true);
    p.advance(100000);
    p.emit('pageshow');
    expired(p);
});

test('设备倒钟、慢钟和初次读取已失效均不续期', () => {
    const back = simulated();
    back.advance(12000);
    back.emit('focus');
    back.advance(-1000, 100);
    back.emit('click');
    expired(back);
    const slow = simulated();
    slow.advance(30000, 120000);
    slow.emit('visibilitychange');
    expired(slow);
    expired(simulated({start: end}));
    expired(simulated({start: '2024-12-31T23:57:59.999+08:00'}));
});

test('时间戳格式、跨天和超期矛盾时不显示七日卡', () => {
    for (const bad of ['', null, 5, '2024-12-31T23:59', '2024-02-30T00:00:00.000+08:00',
        '2024-12-31T15:59:00.000Z', '2025-01-01T00:00:00.001+08:00', open]) {
        expired(simulated({expiresAt:bad}));
    }
    expired(simulated({checkedAt:'2024-12-31T11:59:59.999+08:00'}));
    expired(simulated({checkedAt:null}));
});

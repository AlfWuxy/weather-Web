'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {watchWeek} = require('../static/js/forecast_expiry.js');

const server = Date.parse('2026-12-31T23:59:30+08:00');
const batch = {serverMs: String(server), deadlineMs: String(server + 30000)};

// 不读取本机时间。网页打开前的请求耗时、设备时钟、单调时钟可分别推进。
function open({data = batch, loading = 1200, difference = 0} = {}) {
    const host = new EventTarget();
    host.document = new EventTarget();
    const timers = new Map();
    const state = {host, timers, expired: 0, wall: server + difference, tick: 70 + loading};
    host.performance = {now: () => state.tick, getEntriesByType: () => [{requestStart: 70}]};
    host.Date = {now: () => state.wall};
    host.clearTimeout = id => timers.delete(id);
    host.setTimeout = (fn, delay) => {
        timers.set(fn, delay);
        return fn;
    };
    watchWeek(data, () => state.expired++, host);
    return state;
}

test('跨年午夜按服务器剩余时间扣除加载耗时，本机日期快慢不改截止时刻', () => {
    for (const difference of [-86400000, 0, 86400000]) {
        const x = open({difference});
        assert.equal(x.expired, 0);
        assert.deepEqual([...x.timers.values()], [28800]);
        x.tick += 28799;
        [...x.timers.keys()][0]();
        assert.deepEqual([...x.timers.values()], [1]);
        x.tick++;
        [...x.timers.keys()][0]();
        assert.equal(x.expired, 1);
        assert.equal(x.timers.size, 0);
    }
});

test('后台休眠或历史复原后立即撤下过期页，后续回拨不恢复', () => {
    for (const type of ['pageshow', 'visibilitychange', 'focus']) {
        const x = open();
        const trigger = type === 'visibilitychange' ? x.host.document : x.host;
        x.wall += 28800;
        trigger.dispatchEvent(new Event(type));
        assert.equal(x.expired, 1);
        x.wall -= 30000;
        trigger.dispatchEvent(new Event(type));
        assert.equal(x.expired, 1);
        assert.equal(x.timers.size, 0);
    }
});

test('反复切回页面不能顺延，设备时间回拨时靠单调时钟到期', () => {
    const x = open();
    for (let i = 1; i <= 4; ++i) {
        x.tick += 7200;
        x.wall -= 10000;
        x.host.dispatchEvent(new Event('pageshow'));
        assert.deepEqual([...x.timers.values()], i === 4 ? [] : [28800 - 7200 * i]);
    }
    assert.equal(x.expired, 1);
});

test('休眠恢复后再回拨，已经过的休眠时长不会被抵消', () => {
    const x = open();
    x.wall += 14000;
    x.host.dispatchEvent(new Event('focus'));
    assert.deepEqual([...x.timers.values()], [14800]);
    x.wall -= 14000;
    x.tick += 14800;
    x.host.dispatchEvent(new Event('pageshow'));
    assert.equal(x.expired, 1);
    assert.equal(x.timers.size, 0);
});

test('慢加载、错误时间和倒序时间均不能激活旧安排', () => {
    assert.equal(open({loading: 30000}).expired, 1);
    for (const data of [{}, {...batch, serverMs: ''}, {...batch, deadlineMs: 'NaN'},
        {...batch, deadlineMs: String(server - 1)}, {...batch, deadlineMs: String(server + 86400001)}]) {
        const x = open({data});
        assert.equal(x.expired, 1);
        assert.equal(x.timers.size, 0);
    }
});

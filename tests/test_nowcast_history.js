// 仅加载历史页的降水脚本，使用合成计时器与 DOM，不访问天气服务。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '../static/js/nowcast-history.js'), 'utf8');
const hour = 3600000;
const origin = Date.parse('2026-08-27T23:00:00+08:00');
const served = origin + 10 * 60000;
const iso = ms => new Date(ms).toISOString();
const nextTick = () => new Promise(resolve => setImmediate(resolve));

function batch() {
    const timeline = [0, 39.99, 40, 70, 100, 7].map((probability, index) => ({
        time: iso(origin + index * hour), end: iso(origin + (index + 1) * hour),
        precipitation_probability: probability,
    }));
    return {
        success: true, served_at: iso(served).replace('.000Z', '.000123+00:00'),
        data: {
            location: '都昌县', timezone: 'Asia/Shanghai', source: 'Open-Meteo',
            product: 'hourly_forecast', available: true,
            units: { precipitation_probability: '%' }, update_time_kind: 'retrieved',
            fetched_at: '2026-08-27T23:10:00+08:00', expires_at: iso(served + 120000), timeline,
        },
    };
}

function load() {
    const requests = [];
    const handlers = {};
    const timers = new Map();
    let device = 0, elapsed = 0, id = 0;
    function listen(event, fn) { handlers[event] = fn; }
    function node() {
        return {
            children: [], setAttribute(k, v) { this[k] = v; },
            append(...items) { this.children.push(...items); },
            replaceChildren(...items) { this.children = items; },
            addEventListener: listen,
        };
    }
    const list = node(), status = node(), retry = node();
    const panel = {
        dataset: { endpoint: '/api/v1/weather/nowcast?hours=6' },
        querySelector: s => ({ ol: list, button: retry, '[role="status"]': status })[s],
    };
    class Wall extends Date {
        // 设备的绝对时间故意与服务端不同。
        static now() { return served + 5 * hour + device; }
    }
    vm.runInNewContext(script, {
        Date: Wall, performance: { now: () => elapsed }, AbortController,
        window: { addEventListener: listen },
        document: {
            getElementById: key => key === 'historyNowcast' ? panel : null,
            createElement: node, addEventListener: listen,
        },
        setTimeout(fn, delay) { timers.set(++id, { fn, delay }); return id; },
        clearTimeout(key) { timers.delete(key); },
        fetch: (url, options) => new Promise((resolve, reject) => {
            requests.push({url, options, resolve, reject});
        }),
    });
    return {
        list, status, retry, handlers, timers, requests,
        async respond(payload, index = requests.length - 1, ok = true) {
            requests[index].resolve({ ok, json: async () => payload });
            await nextTick();
        },
        tick(ms, wall = ms) { elapsed = ms; device = wall; handlers.visibilitychange(); },
    };
}

test('跨午夜明示两个日期，不读本机日期，也不把近阈值概率舍入', async () => {
    const page = load();
    assert.equal(page.list.hidden, true);
    const [{ url, options }] = page.requests;
    assert.equal(url, '/api/v1/weather/nowcast?hours=6');
    assert.equal(options.cache, 'no-store');
    assert.equal(options.referrerPolicy, 'no-referrer');
    assert.equal(options.mode, 'same-origin');
    await page.respond(batch());
    assert.equal(page.list.hidden, false);
    assert.equal(page.list.children.length, 6);
    assert.match(page.status.textContent, /08\/27 23:10 获取，23:12 到期/);
    const rows = page.list.children.map(item => item.children);
    assert.equal(rows[0][0].textContent, '08/27 23:00 至 08/28 00:00');
    assert.equal(rows[1][0].textContent, '08/28 00:00 至 01:00');
    assert.deepEqual(rows.map(items => items[1].textContent), ['0%', '39.99%', '40%', '70%', '100%', '7%']);
    assert.deepEqual(rows.map(items => items[2].value), [0, 39.99, 40, 70, 100, 7]);
});

test('缺测、伪造、错误单位、错误时钟和时段断裂均不展示降水条', async () => {
    const changes = [
        p => { p.success = false; }, p => { p.data.available = false; },
        p => { p.data.timeline.pop(); }, p => { p.data.timeline[2].time = p.data.timeline[3].time; },
        p => { p.data.timeline[3].end = '2026-08-28T03:00:00'; },
        p => { p.served_at = p.data.expires_at; }, p => { p.served_at = '2026-02-30T00:00:00Z'; },
        p => { p.data.expires_at = iso(served + 1800001); }, p => { p.data.fetched_at = iso(served + 1); },
        p => { p.data.source = 'other'; }, p => { p.data.location = '其他县'; },
        p => { p.data.units.precipitation_probability = 'mm'; },
        ...[null, false, NaN, '0', -1, 101].map(value => p => { p.data.timeline[4].precipitation_probability = value; }),
    ];
    for (const change of changes) {
        const page = load(), payload = batch();
        change(payload);
        await page.respond(payload);
        assert.equal(page.list.hidden, true);
        assert.equal(page.list.children.length, 0);
        assert.equal(page.timers.size, 0);
        assert.equal(page.retry.disabled, false);
        assert.match(page.status.textContent, /无法核对/);
    }
});

test('请求耗时、定时器、休眠和时钟回退不能延长有效期', async () => {
    for (const wall of [-1000, 120000]) {
        const page = load();
        page.tick(2500);
        await page.respond(batch());
        assert.equal(page.timers.size, 1);
        assert.equal([...page.timers.values()][0].delay, 117500);
        page.tick(119999);
        assert.equal(page.list.hidden, false);
        page.tick(wall < 0 ? 120000 : 119999, wall);
        assert.equal(page.list.hidden, true);
        assert.equal(page.list.children.length, 0);
        assert.equal(page.timers.size, 0);
        assert.match(page.status.textContent, /已过期/);
        page.tick(0);
        assert.equal(page.list.hidden, true);
    }
    const delayed = load();
    delayed.tick(120001);
    await delayed.respond(batch());
    assert.equal(delayed.list.hidden, true);
});

test('过期重查与缓存恢复不会复用上一页的数据或延迟返回的报文', async () => {
    const page = load();
    await page.respond(batch());
    page.handlers.pagehide();
    assert.equal(page.list.hidden, true);
    page.handlers.pageshow({persisted: true});
    assert.equal(page.timers.size, 0);
    page.handlers.click();
    const pending = page.requests[1];
    assert.equal(page.retry.disabled, true);
    [...page.timers.values()][0].fn();
    assert.equal(pending.options.signal.aborted, true);
    page.handlers.click();
    const fresh = batch();
    fresh.data.timeline[0].precipitation_probability = 61;
    await page.respond(fresh);
    await page.respond(batch(), 1);
    assert.equal(page.list.children[0].children[1].textContent, '61%');
    page.handlers.click();
    await page.respond(batch(), 3, false);
    assert.equal(page.list.hidden, true);
    assert.equal(page.list.children.length, 0);
    page.handlers.click();
    page.requests[4].reject(new Error('合成断网'));
    await nextTick();
    assert.equal(page.retry.disabled, false);
    assert.match(page.status.textContent, /无法核对/);
});

/* 合成时间轴只做边界检查，不访问上游，也不进入网页实际运行。 */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {read, timestamp, period, key, travel, compare, segment, paired, farmPair, farmSummary,
    elapsedClock, received, batchWindow, tomorrowPair} = require('../static/js/trip_reference.js');

const H = 3600000;
const t = Date.parse('2024-12-31T22:00:00+08:00');
const now = t + H / 6;
const stamp = i => key(t + i * H);
function payload(reference = 'duchang') {
    return {
        schema: 'duchang-trip-v2', source: 'Open-Meteo', issued_at: null, reference,
        fetched_at: key(now), expires_at: key(now + H / 2), offset_km: 3.22, grid_lon: 116.2, grid_lat: 29.27,
        units: {temperature: '°C', relative_humidity: '%', apparent_temperature: '°C',
            wind_speed_ms: 'm/s', precipitation_mm: 'mm', precipitation_probability: '%'},
        timeline: Array.from({length: 48}, (_, i) => ({
            time: stamp(i), end: stamp(i + 1), temperature: i - 2, relative_humidity: i * 2,
            apparent_temperature: 20 - i, wind_speed_ms: i / 100, precipitation_mm: i === 47 ? 3.2 : 0,
            precipitation_probability: i * 2
        }))
    };
}

test('北京时间解析、跨年和到期时刻不受浏览器所在时区影响', () => {
    assert.equal(timestamp(key(now)), now);
    assert.equal(period(t + H, t + 4 * H), '12月31日 23:00 至 1月1日 02:00');
    for (const stamp of ['2024-12-31T22:00:00', '2025-02-30T23:00:00+08:00', '2024-12-31T14:00:00Z']) {
        assert.ok(Number.isNaN(timestamp(stamp)));
    }
    const data = payload();
    assert.ok(read(data, 'duchang', now));
    for (const bad of [now - 1, now + H / 2, NaN, 'now']) assert.equal(read(data, 'duchang', bad), null);
    data.fetched_at = key(t + 0.75 * H);
    data.expires_at = stamp(1);
    assert.ok(read(data, 'duchang', t + H - 1));
    assert.equal(read(data, 'duchang', t + H), null);
    data.expires_at = key(t + 1.25 * H);
    assert.equal(read(data, 'duchang', t + H - 1), null);
});

test('不接受错点、过期、未核字段和冒用的单位', () => {
    assert.equal(read(payload('cailing'), 'duchang', now), null);
    for (const patch of [
        {is_demo: true}, {is_mock: true}, {is_stale: true}, {available: false}, {success: false},
        {schema: 'v1'}, {issued_at: stamp(0)}, {source: 'Other'}, {reference: 'private'},
        {offset_km: '1'}, {offset_km: 15.01}, {grid_lon: 121}, {grid_lat: undefined},
        {units: {...payload().units, wind_speed_ms: 'km/h'}}, {timeline: payload().timeline.slice(0, 47)}
    ]) assert.equal(read({...payload(), ...patch}, 'duchang', now), null);
    for (const patch of [
        {time: stamp(3)}, {end: stamp(4)}, {temperature: true}, {apparent_temperature: undefined},
        {relative_humidity: -1}, {wind_speed_ms: Infinity}, {precipitation_probability: 100.1},
        {precipitation_mm: NaN}, {risk: 'unknown'}
    ]) {
        const data = payload();
        Object.assign(data.timeline[4], patch);
        assert.equal(read(data, 'duchang', now), null);
    }
    const data = payload();
    for (const row of data.timeline) for (const field of Object.keys(data.units)) row[field] = null;
    assert.equal(read(data, 'duchang', now), null);
});

test('两地时间分开选择，1 至 3 小时穷举，两个时段必须都在当前时钟内且不重叠', () => {
    const a = read(payload(), 'duchang', now);
    const b = read(payload('cailing'), 'cailing', now);
    for (const n of [1, 2, 3]) {
        for (let i = 0; i < 48; i++) for (let j = 0; j < 48; j++) {
            const pair = travel(a, b, stamp(i), stamp(j), n);
            assert.equal(Boolean(pair), i >= 1 && j >= i + n && j + n <= 48);
            if (pair) {
                assert.equal(pair.out.end - pair.out.start, n * H);
                assert.equal(pair.home.start, t + j * H);
                assert.equal(pair.home.rows.length, n);
                assert.equal(pair.home.rows.at(-1).time, stamp(j + n - 1));
            }
        }
    }
    assert.equal(travel(a, {...b, start: b.start + H}, stamp(1), stamp(7), 3), null);
    assert.equal(segment(a, stamp(0), 1), null);
    assert.equal(segment(a, stamp(1), 4), null);
    assert.equal(segment(a, stamp(1), '2'), null);
    assert.equal(segment(a, stamp(47), 1).stats.precipitation_mm.high, 3.2);
    assert.equal(travel(null, b, '', stamp(2), 2).out, null);
    assert.equal(travel(a, null, stamp(2), '', 2).home, null);
    assert.equal(travel(a, null, stamp(2), stamp(5), 2), null);
    assert.equal(travel(a, b, '无效', '', 2), null);
});

test('缺失一项只撤掉对应指标汇总，零度、零风和零降水可见', () => {
    for (const field of Object.keys(payload().units)) {
        const data = payload();
        data.timeline[1][field] = null;
        const leg = segment(read(data, 'duchang', now), stamp(1), 3);
        assert.equal(leg.stats[field], null);
        assert.equal(Object.values(leg.stats).filter(v => v === null).length, 1);
        assert.equal(leg.rows[1].temperature, 0);
    }
    const data = payload();
    data.timeline[1].wind_speed_ms = 0;
    const leg = segment(read(data, 'duchang', now), stamp(1), 3);
    assert.deepEqual(leg.stats.wind_speed_ms, {low: 0, high: 0.03});
    assert.deepEqual(leg.stats.precipitation_mm, {low: 0, high: 0});
    assert.deepEqual(leg.stats.temperature, {low: -1, high: 1});
    assert.equal(leg.stats.precipitation_probability.high, 6);
});

test('湿热与寒冷均保留，缺体感时不拿气温代替，也不假造整段降水概率', () => {
    const a = payload(), b = payload('cailing');
    a.timeline[1].temperature = 33;
    a.timeline[1].relative_humidity = 80;
    a.timeline[1].apparent_temperature = 40.3;
    b.timeline[5].temperature = 2;
    b.timeline[5].apparent_temperature = -2.1;
    const parts = () => travel(read(a, 'duchang', now), read(b, 'cailing', now), stamp(1), stamp(5), 1);
    assert.match(compare(parts()), /体感低 42.4°C/);
    assert.match(compare(parts()), /风速高 0.04 m\/s/);
    assert.match(compare(parts()), /最高小时降水概率从 2% 到 10%/);
    assert.doesNotMatch(compare(parts()), /整体概率|安全|风险低/);
    b.timeline[5].apparent_temperature = null;
    assert.match(compare(parts()), /体感有缺项/);
    assert.doesNotMatch(compare(parts()), /42.4|31°C/);
});

test('体感和气温取同一整点，湿度和风速不从其余两小时借值', () => {
    const data = payload();
    const view = () => paired(segment(read(data, 'duchang', now), stamp(1), 3));
    data.timeline[2].temperature = 10;
    data.timeline[2].apparent_temperature = -20;
    assert.equal(view(), '00:00 气温 10°C，体感 -20°C，湿度 4%，风速 0.02 m/s。');
    data.timeline[2].wind_speed_ms = null;
    assert.doesNotMatch(view(), /风速/);
    data.timeline[1].apparent_temperature = null;
    assert.equal(view(), '');
});

test('农活两段可以重叠或提前，出门和回程不能按备选时段处理', () => {
    const p = read(payload(), 'duchang', now);
    for (const [x, y] of [[2, 3], [3, 2], [8, 1], [44, 45]]) {
        assert.ok(farmPair(p, stamp(x), stamp(y), 3));
        assert.equal(travel(p, p, stamp(x), stamp(y), 3), null);
    }
    for (const [x, y] of [[1, 1], [0, 4], [47, 1], [2, 46]]) {
        assert.equal(farmPair(p, stamp(x), stamp(y), 3), null);
    }
    for (const span of [0, 4, true, '2', null]) assert.equal(farmPair(p, stamp(1), stamp(2), span), null);
    assert.match(farmSummary(farmPair(p, stamp(1), '', 2), 'heat'), /选齐/);
    assert.match(farmSummary(farmPair(p, stamp(1), stamp(4), 3), 'other'), /先选择/);
});

test('农活避热与避冷用不同的体感极值，保留风和降水的取舍', () => {
    const data = payload();
    const hours = [[2, 38, 1], [3, 33, 0], [4, 32, 1], [5, 36, 1]];
    for (const [i, feels, rain] of hours) {
        Object.assign(data.timeline[i], {apparent_temperature: feels, precipitation_mm: rain});
    }
    const p = read(data, 'duchang', now);
    const pair = farmPair(p, stamp(2), stamp(4), 2);
    const a = farmSummary(pair, 'heat'), b = farmSummary(pair, 'cold');
    assert.match(a, /最高体感低 2°C/);
    assert.match(b, /最低体感低 1°C/);
    assert.match(a, /方向不同/);
    assert.match(a, /风速从 0.03 m\/s 到 0.05 m\/s/);
    assert.match(a, /时段总降水量从 1 mm 到 2 mm/);
    assert.doesNotMatch(a, /单小时最大降水量从/);
    assert.match(a, /小时降水概率从 6% 到 10%/);
    assert.doesNotMatch(b, /适宜|安全|推荐|方向不同/);
});

test('农活某一项缺失只撤去该项比较，不用零值替代', () => {
    for (const k of ['wind_speed_ms', 'temperature', 'relative_humidity', 'precipitation_mm',
        'precipitation_probability', 'apparent_temperature']) {
        const data = payload();
        data.timeline[5][k] = null;
        const pair = farmPair(read(data, 'duchang', now), stamp(1), stamp(4), 3);
        const summary = farmSummary(pair, 'heat');
        assert.match(summary, /有缺项/);
        assert.doesNotMatch(summary, /NaN|undefined|null|适合|安全/);
        assert.equal(pair.home.stats[k], null);
        if (k === 'precipitation_mm') assert.doesNotMatch(summary, /总降水量从|单小时最大降水量从/);
        if (k === 'apparent_temperature') assert.doesNotMatch(summary, /最高体感[高低]/);
    }
});

function device(wallTime) {
    let tick = 0, wall = wallTime;
    const elapsed = elapsedClock({Date: {now: () => wall}, performance: {now: () => tick}});
    return {elapsed, advance(ms, wallMs = ms) { tick += ms; wall += wallMs; }};
}

function sent(code, fetched, served) {
    const data = payload(code);
    const start = Math.floor(fetched / H) * H;
    data.fetched_at = key(fetched);
    data.expires_at = key(Math.min(start + H, fetched + H / 2));
    data.timeline.forEach((row, i) => {
        row.time = key(start + H * i);
        row.end = key(start + H * (i + 1));
    });
    return received({success: true, data}, code, String(served));
}

test('缺少送出时钟或时刻冲突不可借用设备日期、取回时刻或未知报文', () => {
    const body = {success: true, data: payload()};
    for (const header of [null, undefined, 0, now, 'missing', '', String(now / 1000), ' ' + now,
        now + ',' + now, String(now - 1), String(now + H / 2), key(now)]) {
        assert.equal(received(body, 'duchang', header), null);
    }
    assert.equal(received({...body, success: false}, 'duchang', String(now)), null);
    assert.equal(received({...body, time: now}, 'duchang', String(now)), null);
    const p = received(body, 'duchang', String(now));
    assert.equal(p.served, now);
    assert.equal(batchWindow([null], () => 0), null);
    assert.equal(batchWindow([p], elapsedClock({Date: {now: () => now}})), null);
    const host = device(now);
    host.advance(-1);
    assert.equal(batchWindow([p], host.elapsed), null);
});

test('设备快慢与跨年不影响北京明天。两种模式都在北京零点到期', () => {
    const midnight = t + 2 * H;
    const served = midnight - 5 * 60000;
    const p = sent('duchang', midnight - 20 * 60000, served);
    for (const offset of [-24 * H, -10 * 60000, -10000, 0, 10 * 60000, 72 * H]) {
        const host = device(served + offset);
        host.advance(1234);
        const batch = batchWindow([p], host.elapsed);
        assert.equal(batch.expires, midnight);
        assert.equal(batch.remaining(), 300000 - 1234);
        const times = tomorrowPair(p.start, false);
        const work = tomorrowPair(p.start, true);
        assert.deepEqual(times, ['2025-01-01T08:00:00+08:00', '2025-01-01T16:00:00+08:00']);
        assert.deepEqual(work, ['2025-01-01T06:00:00+08:00', '2025-01-01T09:00:00+08:00']);
        assert.ok(travel(p, p, ...times, 3));
        assert.ok(farmPair(p, ...work, 2));
        host.advance(300000 - 1235);
        assert.equal(batch.remaining(), 1);
        host.advance(1);
        assert.equal(batch.remaining(), 0);
        assert.equal(batchWindow([p], host.elapsed), null);
    }
    const fresh = sent('duchang', midnight, midnight);
    assert.equal(tomorrowPair(fresh.start, true)[0], '2025-01-02T06:00:00+08:00');
});

test('休眠、调快再回拨设备时钟都不能延长期限', () => {
    const p = sent('duchang', now, now);
    const host = device(now - 3600000);
    const batch = batchWindow([p], host.elapsed);
    host.advance(0, 600000);
    assert.equal(batch.remaining(), 1200000);
    host.advance(600000, -600000);
    assert.equal(batch.remaining(), 600000);
    host.advance(50000, 600000);
    assert.equal(batch.remaining(), 0);
    host.advance(0, -300000);
    assert.equal(batch.remaining(), 0);
});

test('多点并行等候也扣时，最早失效者限制整组。单查可保留仍有效的另一点', () => {
    const a = sent('duchang', now, now + 29 * 60000);
    const b = sent('cailing', now + 5 * 60000, now + 29 * 60000 + 800);
    for (const pair of [[a, b], [b, a]]) {
        const host = device(now);
        host.advance(1200);
        const group = batchWindow(pair, host.elapsed);
        assert.equal(group.valid.length, 2);
        assert.equal(group.remaining(), 58000);
        assert.equal(group.expires, a.expires);
        host.advance(58000);
        assert.equal(group.remaining(), 0);
        assert.deepEqual(batchWindow(pair, host.elapsed).valid, [b]);
        assert.equal(batchWindow([null, b], host.elapsed).remaining(), 300000);
        host.advance(300000);
        assert.equal(batchWindow(pair, host.elapsed), null);
    }
    const after = sent('cailing', t + H, t + H);
    assert.deepEqual(batchWindow([a, after], () => 0).valid, [after]);
});

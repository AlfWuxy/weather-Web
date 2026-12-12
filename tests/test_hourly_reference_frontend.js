/* 用合成时间轴检查页面，不访问上游。 */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {read, timestamp, range, segment, travel} = require('../static/js/hourly-reference.js');

const start = Date.parse('2024-12-31T22:00:00+08:00');
const hour = 3600000;
const now = start + hour / 6;
const at = ms => new Date(ms + 8 * hour).toISOString().slice(0, 19) + '+08:00';
function payload(n = 24) {
    return {
        available: true, schema: 'duchang-hourly-v1', source: 'Open-Meteo',
        reference: 'duchang_county', offset_km: 1.23, generated_at: at(now),
        issued_at: null, expires_at: at(now + hour / 2),
        timeline: Array.from({length: n}, (_, i) => ({
            time: at(start + i * hour), end: at(start + (i + 1) * hour),
            temperature: i - 2, precipitation_probability: (i * 17) % 101, precipitation_mm: 0
        }))
    };
}

test('时区和跨年日历固定在北京时间', () => {
    assert.equal(timestamp(at(now)), now);
    for (const value of ['2024-12-31T22:00:00Z', '2024-12-31T22:00:00', '2025-02-30T01:00:00+08:00']) {
        assert.ok(Number.isNaN(timestamp(value)));
    }
    assert.equal(range(start + hour, start + 4 * hour), '12月31日 23:00 至 1月1日 02:00');
    const data = payload(6);
    assert.equal(read(data, 6, now).rows.length, 6);
    assert.equal(read(data, 24, now), null);
    assert.equal(read(data, 6, now - 1), null);
    assert.equal(read(data, 6, now + hour / 2), null);
    data.generated_at = at(start + 0.75 * hour);
    data.expires_at = at(start + hour);
    assert.ok(read(data, 6, start + hour - 1));
    assert.equal(read(data, 6, start + hour), null);
});

test('部分缺测不能报整段峰值，真实零值保留', () => {
    const data = payload();
    const key = data.timeline[1].time;
    const a = segment(read(data, 24, now), key);
    assert.equal(a.low, -1);
    assert.equal(a.rows[1].degrees, 0);
    assert.equal(a.high, 1);
    assert.equal(a.chance, 51);
    data.timeline[2].temperature = null;
    const b = segment(read(data, 24, now), key);
    assert.equal(b.high, null);
    assert.equal(b.low, null);
    assert.equal(b.chance, 51);
    data.timeline[1].precipitation_probability = null;
    assert.equal(segment(read(data, 24, now), key).chance, null);
    for (const r of data.timeline) r.precipitation_probability = 0;
    assert.equal(segment(read(data, 24, now), key).chance, 0);
});

test('拒收时钟、网格、单位范围或来源有问题的记录', () => {
    for (const change of [{available: 1}, {is_mock: true}, {stale: true}, {success: false},
        {data_source: 'Other'}, {temperature_estimated: true}, {is_stale: true}, {schema: 'unknown'}, {source: 'other'}, {issued_at: at(start)},
        {offset_km: '3'}, {offset_km: -1}, {offset_km: 15.01}, {reference: 'unscoped'}, {generated_at: null},
        {expires_at: at(now + hour)}]) {
        assert.equal(read({...payload(), ...change}, 24, now), null);
    }
    for (const change of [{is_demo: true}, {risk_level: '低'}, {temperature: false}, {temperature: undefined}, {temperature: 68},
        {time: at(start)}, {end: at(start)}, {precipitation_probability: -1},
        {precipitation_probability: true}, {precipitation_probability: NaN},
        {precipitation_mm: 1001}, {precipitation_mm: Infinity}]) {
        const data = payload();
        Object.assign(data.timeline[2], change);
        assert.equal(read(data, 24, now), null);
    }
    const data = payload();
    for (const r of data.timeline) r.temperature = r.precipitation_mm = r.precipitation_probability = null;
    assert.equal(read(data, 24, now), null);
});

test('允许只看回程，两个片段互不重叠，不使用已开始或越界时段', () => {
    const data = payload();
    const pack = read(data, 24, now);
    const time = i => data.timeline[i].time;
    assert.ok(travel(pack, '', time(1)).home);
    assert.equal(travel(pack, '', time(1)).out, null);
    assert.ok(travel(pack, time(21), '').out);
    assert.equal(travel(pack, '未知', ''), null);
    for (let i = 0; i < 24; i++) for (let j = 0; j < 24; j++) {
        const pair = travel(pack, time(i), time(j));
        assert.equal(Boolean(pair), i >= 1 && j >= i + 3 && j <= 21);
        if (pair) {
            assert.equal(pair.out.end - pair.out.start, 3 * hour);
            assert.equal(pair.home.end - pair.home.start, 3 * hour);
            assert.equal(pair.home.rows[2].degrees, j);
        }
    }
});

test('前一天早晨能看次日下午，跨日降水仍用最后一个结束点', () => {
    const data = payload(48);
    const morning = Date.parse('2024-12-31T07:00:00+08:00');
    data.generated_at = at(morning);
    data.expires_at = at(morning + hour / 2);
    data.timeline.forEach((row, i) => {
        row.time = at(morning + i * hour);
        row.end = at(morning + (i + 1) * hour);
    });
    const pack = read(data, 48, morning);
    const key = i => data.timeline[i].time;
    const pair = travel(pack, key(25), key(33));
    assert.equal(range(pair.home.start, pair.home.end), '1月1日 16:00 至 19:00');
    assert.equal(pair.home.rows[2].key, '2025-01-01T18:00:00+08:00');
    for (let i = 0; i < 48; i++) for (let j = 0; j < 48; j++) {
        assert.equal(Boolean(travel(pack, key(i), key(j))), i >= 1 && j >= i + 3 && j <= 45);
    }
    assert.equal(segment(pack, key(45)).rows[2].until, morning + 48 * hour);
    assert.equal(read(data, 24, morning), null);
});

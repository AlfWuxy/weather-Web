/* 只使用受版本控制的公开汇总资料。可单独运行 node --test tests/js/duchang-comparison.test.cjs。 */
'use strict';

const assert = require('node:assert/strict');
const { createHash, webcrypto } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');
const { TextDecoder } = require('node:util');

const source = resolve(__dirname, '../../static/js/duchang-comparison.js');
const model = require(source);
const { cells } = require('../../static/data/gis/duchang_spatial_fusion_evidence.json');
const roads = require('../../static/data/gis/duchang_route_evidence.json');
const sample = cells.find(c => c.comparison_status === 'eligible');
const digest = data => createHash('sha256').update(data).digest('hex');
const valid = x => x.route.distance !== null;
const sorted = (result, key) => [...result.results.values()].filter(x => Number.isFinite(x[key]))
    .sort((x, y) => x[key + 'Rank'] - y[key + 'Rank']);
const ids = (result, key) => sorted(result, key).map(x => x.id);
const overlap = (a, b) => {
    const right = new Set(b);
    return a.filter(id => right.has(id)).length;
};

test('两轴主图逐格与 Python 冻结分值和名次完全相同，待核格没有分数', () => {
    const result = model.compute(cells, roads);
    assert.deepEqual([cells.length, result.results.size, result.n, result.nRoute], [2593, 2593, 1606, 326]);
    const counts = {eligible: 0, water_review: 0, no_population: 0};
    for (const row of cells) {
        const status = !row.positive_population_support ? 'no_population' :
            row.permanent_water_pct >= 50 ? 'water_review' : 'eligible';
        counts[status]++;
        assert.equal(row.comparison_status, status);
        assert.equal(roads.cells[row.cell_id].status, status);
        const value = result.results.get(row.cell_id);
        if (row.comparison_status !== 'eligible') {
            assert.deepEqual([value.a, value.b, value.route.distance], [null, null, null]);
            assert.equal(value.aRank, undefined);
            assert.equal(value.bRank, undefined);
        } else {
            assert.deepEqual([value.a, value.b, value.aRank, value.bRank], [
                row.hvi_intensity_score, row.risk_burden_score,
                row.hvi_intensity_rank_county, row.risk_burden_rank_county,
            ], row.cell_id);
        }
    }
    assert.deepEqual(counts, {eligible: 1606, water_review: 115, no_population: 872});
    assert.equal(result.results.get('h28v06-r0099-c0198').a, null);
    const a = ids(result, 'a');
    const b = ids(result, 'b');
    assert.deepEqual([50, 100, 200].map(n => overlap(a.slice(0, n), b.slice(0, n))), [1, 17, 73]);
    assert.equal(result.common, 17);
    const alternate = model.compute([...cells].reverse(), undefined);
    for (const key of ['a', 'b']) assert.deepEqual(ids(alternate, key), ids(result, key));
});

test('原排序用独立冻结的全体格号摘要逐一核验，重合数相同不保证名次相同', () => {
    // 旧版两张图各按 position 升序排列，格号以单个换行分隔，末尾无换行。
    const old = model.compute(cells, roads, {method: 'historical', days: 'paired'});
    assert.equal(old.q.days, 'all');
    assert.equal(digest(ids(old, 'a').join('\n')), '184bca3b3b4c6e7836f6572d4665e9c31962a53d35a5486391d05eafcd8d9fc0');
    assert.equal(digest(ids(old, 'b').join('\n')), 'a6821c63f3baa5bd49ce5741cdab986ee6bfa197a87c97ceb4b8d5e44694389a');
    const equal = model.compute(cells, roads, {method: 'equal'});
    assert.equal(old.common, 29);
    assert.equal(equal.common, 29);
    for (const key of ['a', 'b']) {
        assert.notDeepEqual(ids(old, key).slice(0, 100), ids(equal, key).slice(0, 100));
    }
});

test('原序筛选、距离计分和取样改变分别核验', () => {
    // 分开采样重合、共同产品日重合、格心有往返的两个前百计数、只筛选重合、加权重合。
    for (const [method, all, paired, left, right, screened, added] of [
        ['historical', 29, 29, 26, 57, 49, 45],
        ['ranked', 23, 23, 23, 58, 57, 56],
        ['fixed_geo', 21, 30, 17, 53, 62, 63],
        ['equal', 29, 37, 28, 55, 74, 69],
        ['fixed', 17, 26, 17, 51, 57, 61],
        ['no_surface', 13, 21, 10, 49, 44, 48],
    ]) {
        const base = model.compute(cells, roads, {method});
        const subset = cells.filter(c => valid(base.results.get(c.cell_id)));
        const sameScores = model.compute(subset, roads, {method});
        const restricted = model.compute(cells, roads, {method, access: 'filter'});
        assert.deepEqual([restricted.n, restricted.common], [326, screened]);
        const combined = model.compute(cells, roads, {method, access: 'combine'});
        assert.deepEqual([base.common, model.compute(cells, roads, {method, days: 'paired'}).common], [all, paired]);
        assert.deepEqual(['a', 'b'].map(key => sorted(base, key).slice(0, 100).filter(valid).length), [left, right]);
        assert.deepEqual([sameScores.n, sameScores.common, combined.n, combined.common], [326, screened, 326, added]);
        for (const key of ['a', 'b']) {
            const original = sorted(base, key).filter(valid).map(x => x.id);
            assert.deepEqual(ids(sameScores, key), original);
            assert.deepEqual(ids(restricted, key), original);
        }
    }
});

test('两类起点、四档接入和四套涉水假设逐一核验，缺路不计为零公里', () => {
    const base = model.compute(cells, roads);
    for (const radius of ['100', '200', '250', '500']) {
        for (const water of ['strict', 'short', 'medium', 'all']) {
            const expected = roads.summary[radius][water];
            const both = [];
            for (const start of ['center', 'settlements']) {
                const run = model.compute(cells, roads, {start, radius, water});
                const screened = model.compute(cells, roads, {start, radius, water, access: 'filter'});
                const filtered = model.compute(cells, roads, {start, radius, water, access: 'combine'});
                const target = start === 'center' ? expected.centers : expected.settlement_cells;
                assert.deepEqual([run.nRoute, run.n, run.common, screened.n, filtered.n], [target, 1606, 17, target, target]);
                for (const key of ['a', 'b']) {
                    assert.deepEqual(ids(screened, key), sorted(run, key).filter(valid).map(row => row.id));
                }
                for (const key of ['a', 'b']) assert.deepEqual(ids(run, key), ids(base, key));
                let count = 0;
                for (const row of run.results.values()) {
                    const c = filtered.results.get(row.id);
                    const keep = screened.results.get(row.id);
                    count += row.route.count;
                    if (!valid(row)) {
                        assert.deepEqual([c.a, c.b, keep.a, keep.b], [null, null, null, null]);
                        continue;
                    }
                    assert.deepEqual([keep.a, keep.b], [row.a, row.b]);
                    const values = row.route.candidates.map(x => (x.out + x.back) / 1000).sort((a, b) => a - b);
                    const low = Math.floor((values.length - 1) / 2);
                    const high = Math.floor(values.length / 2);
                    assert.equal(row.route.distance, (values[low] + values[high]) / 2);
                    const contribution = 20 * Math.min(1, row.route.distance / 40);
                    for (const key of ['a', 'b']) {
                        assert.ok(Math.abs(c[key] - 0.8 * row[key] - contribution) < 1e-8);
                    }
                }
                assert.equal(count, start === 'center' ? expected.centers : expected.settlements);
                both.push(ids(filtered, 'a'));
            }
            assert.equal(overlap(...both), expected.both);
            assert.equal(new Set(both.flat()).size, expected.either);
        }
    }
});

test('接入与涉水判定含等号边界，往返和多聚落中位数不取捷径', () => {
    const leg = (v, wet = 0) => ({out_m: v, back_m: v * 2, max_wet_m: wet, facility_offset_m: 200});
    const point = route => ({offset_m: 200, access: 'clear', routes: {
        strict: route, short: route, medium: route, all: route,
    }});
    const km = (data, water = 'strict') => model.estimate({status: 'eligible', center: data},
        model.options({water})).distance;
    assert.equal(km(point(leg(0))), 0);
    assert.equal(km(point(leg(1000))), 3);
    assert.equal(km(point(leg(1000, 0.1))), null);
    assert.equal(km(point(leg(1000, 29.9)), 'short'), 3);
    assert.equal(km(point(leg(1000, 30)), 'short'), null);
    assert.equal(km(point(leg(1000, 100)), 'medium'), 3);
    assert.equal(km(point(leg(1000, 100.1)), 'medium'), null);
    assert.equal(km(point(leg(1000, 100.1)), 'all'), 3);
    for (const raw of [
        {...point(leg(1000)), offset_m: 201}, {...point(leg(1000)), access: 'water'},
        point({...leg(1000), back_m: null}), point({...leg(1000), facility_offset_m: 201}),
        point({...leg(1000), out_m: '1000'}), point(leg(-1)), point(leg(NaN)), point(leg(Infinity)),
    ]) assert.equal(km(raw, 'all'), null);
    const result = model.estimate({status: 'eligible',
        settlements: [point(leg(2000)), point(leg(1000)), point(null), point(leg(7000)), point(leg(4000))]},
        model.options({start: 'settlements'}));
    assert.deepEqual([result.count, result.total, result.distance, result.min, result.max], [4, 5, 9, 3, 21]);
    const missing = model.estimate({status: 'eligible', center: {...point(null), outbound_only: ['strict']}}, model.defaults);
    assert.match(model.describe(missing), /只核得去程/);
    assert.equal(missing.distance, null);
});

test('状态或排名参照损坏即拒绝，非法查询不能打开涉水或距离加分', () => {
    assert.deepEqual(model.options({water: 'ALL', radius: 5000, method: 'other', access: 'true'}), model.defaults);
    assert.throws(() => model.compute([sample, sample], roads));
    for (const changes of [
        {cell_id: null}, {cell_id: 'x'}, {comparison_status: null}, {positive_population_support: false},
        {permanent_water_pct: 50}, {permanent_water_pct: -1}, {share01: null}, {age65_share_pct: 101},
        {share01: sample.share01 + 1e-5}, {heat01: NaN}, {surface01: '0.1'}, {amount01: false},
        {rank_reference: [1, 2, 3, 4]}, {rank_reference: [2, 3, null, 4]}, {rank_reference: [2, 3, 4]},
        {rank_reference: [2, '3', 4, 5]}, {rank_reference: [2, 3, 4, 3213]}, {paired_heat01: Infinity},
    ]) assert.throws(() => model.compute([{...sample, ...changes}], roads, {method: 'historical'}));
});

test('浏览器校验来源和完整字节，失败不读取替代资料', async () => {
    const location = new URL('https://example.invalid/duchang');
    const window = {location, crypto: webcrypto};
    const bytes = readFileSync(resolve(__dirname, '../../static/data/gis/duchang_route_evidence.json'));
    const hash = digest(bytes);
    let count = 0;
    let ok = true;
    async function fetch(url, options) {
        count++;
        assert.equal(url.origin, location.origin);
        assert.equal(options.credentials, 'same-origin');
        assert.equal(options.redirect, 'error');
        return {ok, arrayBuffer: async () => bytes};
    }
    runInNewContext(readFileSync(source, 'utf8'), {window, URL, fetch, TextDecoder});
    const load = window.DuchangComparison.fetchVerified;
    for (const url of ['https://other.invalid/public', '//other.invalid/public', 'file:///x', 'data:text/plain,{}']) {
        await assert.rejects(load({url, hash}));
    }
    assert.equal(count, 0);
    const url = '/static/data/gis/duchang_route_evidence.json';
    const copies = [];
    const publish = bytes => copies.push(digest(bytes));
    const value = await load({url, hash}, publish);
    assert.deepEqual(copies, [hash]);
    assert.equal(value.schema, roads.schema);
    assert.equal(Object.keys(value.cells).length, cells.length);
    await assert.rejects(load({url, hash: '0'.repeat(64)}, publish));
    ok = false;
    await assert.rejects(load({url, hash}, publish));
    assert.equal(count, 3);
    assert.deepEqual(copies, [hash]);
});

test('在陆地、水面和边界逐格反查真实经纬度，拒绝邻格与图外点', () => {
    const features = JSON.parse(readFileSync(resolve(__dirname, '../../static/data/gis/duchang_heat_exposure_cells.geojson')))
        .features.filter(row => row.properties.cell_id);
    assert.equal(features.length, 2593);
    for (const [index, row] of features.entries()) {
        const r = row.geometry.coordinates[0];
        const [a, b, c, d] = r;
        assert.equal(a[1], b[1]);
        assert.equal(c[1], d[1]);
        assert.ok(a[0] < b[0] && a[1] > d[1] && d[0] < c[0]);
        assert.equal(model.indexAt(features, {lng: row.properties.center_lon_wgs84, lat: row.properties.center_lat_wgs84}), index);
        for (const t of [.03, .97]) {
            const west = a[0] + t * (d[0] - a[0]);
            const east = b[0] + t * (c[0] - b[0]);
            for (const x of [.02, .98]) {
                assert.equal(model.indexAt(features, {lng: west + x * (east - west), lat: a[1] + t * (d[1] - a[1])}), index);
            }
        }
    }
    assert.equal(model.indexAt(features, {lng: 0, lat: 0}), -1);
    assert.equal(model.indexAt(features, {lng: null, lat: 29}), -1);
    const rects = [[0,1],[1,2]].map(([a,b]) => ({geometry: {coordinates:[[[a,1],[b,1],[b,0],[a,0],[a,1]]]}}));
    assert.equal(model.indexAt(rects, {lng: 1, lat: .5}), 1);
    assert.equal(model.indexAt(rects, {lng: 1, lat: 1}), 1);
    assert.equal(model.indexAt(rects, {lng: 2, lat: .5}), -1);
});

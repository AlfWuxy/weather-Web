'use strict';

// 在最小 DOM 中执行真实工作台脚本，检验用户能看到的风险状态而非源码片段。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {createHash} = require('node:crypto');
const test = require('node:test');

const root = path.resolve(__dirname, '..');
const script = fs.readFileSync(path.join(root, 'static/js/heat-risk-workbench.js'), 'utf8');
const geojson = JSON.parse(fs.readFileSync(path.join(root, 'static/data/gis/duchang_heat_exposure_cells.geojson'), 'utf8'));
const workbench = JSON.parse(fs.readFileSync(path.join(root, 'static/data/gis/duchang_heat_risk_workbench.json'), 'utf8'));
const comparisonCode = fs.readFileSync(path.join(root, 'static/js/heat-risk-comparison.js'), 'utf8');
const sourceBytes = Object.fromEntries(Object.entries({
    grid: 'duchang_heat_exposure_cells.geojson', workbench: 'duchang_heat_risk_workbench.json',
    comparison: 'duchang_heat_comparison.json'
}).map(([key, file]) => [key, fs.readFileSync(path.join(root, 'static/data/gis', file))]));
const unknown = '风险暂不可判定';

class Element {
    constructor(tag = 'div') {
        this.tagName = tag;
        this.children = [];
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this.listeners = {};
        this.className = '';
        this.value = '';
        this._text = '';
        this.classList = {
            contains: (name) => this.className.split(' ').includes(name),
            toggle: (name, force) => {
                const enabled = force === undefined ? !this.classList.contains(name) : force;
                const classes = new Set(this.className.split(' ').filter(Boolean));
                enabled ? classes.add(name) : classes.delete(name);
                this.className = [...classes].join(' ');
                return enabled;
            },
            add: (name) => this.classList.toggle(name, true),
            remove: (name) => this.classList.toggle(name, false)
        };
    }
    get textContent() { return this._text + this.children.map((child) => child.textContent).join(''); }
    set textContent(value) { this._text = String(value); this.children = []; }
    append(...nodes) { this.children.push(...nodes); }
    appendChild(node) { this.append(node); return node; }
    replaceChildren(...nodes) { this._text = ''; this.children = [...nodes]; }
    setAttribute(key, value) { this.attributes[key] = String(value); }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    querySelectorAll(selector) {
        const result = [];
        this.children.forEach((child) => {
            if (selector.startsWith('.') && child.classList.contains(selector.slice(1))) result.push(child);
            result.push(...child.querySelectorAll(selector));
        });
        return result;
    }
    scrollIntoView() {}
    focus() {}
    cloneNode(deep) {
        const clone = new Element(this.tagName);
        clone._text = this._text;
        clone.className = this.className;
        if (deep) clone.children = this.children.map((child) => child.cloneNode(true));
        return clone;
    }
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

async function page(search = '', options = {}) {
    const elements = new Map();
    const getElement = (id) => {
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    };
    const buttons = ['daily', 'score', 'bivariate', 'q3_lst_c_mean', 'age65_share_pct'].map((layer) => {
        const button = new Element('button');
        button.dataset.layer = layer;
        return button;
    });
    if (options.comparison) {
        const button = new Element('button');
        button.dataset.layer = 'compare';
        buttons.push(button);
    }
    getElement('heatRiskWorkbench').dataset = {
        geojsonUrl: 'geojson', workbenchUrl: 'workbench', dailyUrl: 'daily', comparisonUrl: 'comparison'
    };
    const document = {
        getElementById: getElement,
        createElement: (tag) => new Element(tag),
        createTextNode: (text) => { const node = new Element('#text'); node.textContent = text; return node; },
        querySelectorAll: (selector) => {
            if (selector.includes('#hrwLayerTabs')) return buttons;
            if (selector.includes('#hrwBasemap')) {
                return ['map', 'imagery', 'none'].map((basemap) => {
                    const button = new Element('button');
                    button.dataset.basemap = basemap;
                    return button;
                });
            }
            return [];
        },
        addEventListener() {}
    };
    let now = Date.parse('2026-09-27T04:00:00Z');
    class TestDate extends Date {
        constructor(...args) { super(...(args.length ? args : [now])); }
        static now() { return now; }
    }
    const requests = [];
    const errors = [];
    const window = {
        location: {search, href: `https://weather.example/heat-exposure-gis${search}`},
        history: {replaceState(_, __, url) { window.location.href = String(url); }},
        matchMedia: () => ({matches: false}),
        addEventListener() {}, setInterval() {}, setTimeout() {}, clearTimeout() {}, print() {},
        crypto: options.altered === 'noCrypto' ? undefined : {
            subtle: {digest: async (_, buffer) => createHash('sha256').update(buffer).digest()}
        }
    };
    const context = vm.createContext({
        document, window, URL, URLSearchParams, Intl, Date: TestDate, TextDecoder, AbortController,
        console: {error: (...args) => errors.push(args)},
        fetch: (url, init) => {
            if (options.comparison && url !== 'daily') {
                const key = url === 'geojson' ? 'grid' : url;
                const data = sourceBytes[key];
                const raw = options.altered === key ? Buffer.concat([data, Buffer.from(' ')])
                    : options.changed === key ? Buffer.from(JSON.stringify({...JSON.parse(data), extra: true})) : data;
                const response = {ok: true, json: async () => JSON.parse(raw), arrayBuffer: async () => raw};
                if (key === 'comparison' && options.pending) {
                    return new Promise((resolve) => { options.pending.resolve = () => resolve(response); });
                }
                return Promise.resolve(response);
            }
            if (url === 'geojson') return Promise.resolve({ok: true, json: async () => options.geodata || geojson});
            if (url === 'workbench') return Promise.resolve({ok: true, json: async () => options.bench || workbench});
            return new Promise((resolve, reject) => requests.push({resolve, reject, init}));
        }
    });
    // 仅测试运行时暴露闭包；业务文件不添加测试开关，也不重写风险算法。
    const exposed = script.replace('    Promise.all([', '    globalThis.hrw = {state, ui, applyDaily, currentHazard, setDay, setLayer, loadDaily, printSheet, renderVillages, fillFor, tooltipFor, refreshAfterMidnight, combineDailyLevel, selectPoi, runSearch, setTownFilter, priorityForDay, renderPoiLabels, safeSourceUrl, referenceName, selectCell, cellLatLngs, locateCell, toMap, fromMap, selectAt, hotspotSegments};\n    Promise.all([');
    if (options.comparison) vm.runInContext(comparisonCode, context, {filename: 'heat-risk-comparison.js'});
    vm.runInContext(exposed, context, {filename: 'heat-risk-workbench.js'});
    await flush();
    if (options.reject) {
        assert.equal(errors.length, 1, '应拒绝不合法的网格数据');
        return {...context.hrw, requests};
    }
    assert.deepEqual(errors, [], '脚本初始化不应异常');
    assert.equal(requests.length, 1, '应完成静态数据初始化并请求逐日预报');
    const api = context.hrw;
    if (!options.keepSelection) api.state.selected = api.state.cells.findIndex((cell) => cell.scored);
    return {...api, requests, window, get: getElement, advance: (value) => { now = Date.parse(value); }};
}

// 独立用两侧边的线性内插判断横截面，避免用被测函数给自己生成期望值。
function pointInReleaseRings(lon, lat) {
    for (const f of geojson.features) {
        if (f.properties.feature_type !== 'modis_cell') continue;
        const [nw, ne, se, sw] = f.geometry.coordinates[0];
        if (lat < sw[1] || lat > nw[1]) continue;
        const t = (lat - sw[1]) / (nw[1] - sw[1]);
        if (lon >= sw[0] + t * (nw[0] - sw[0]) && lon <= se[0] + t * (ne[0] - se[0])) {
            return f.properties.cell_id;
        }
    }
    return null;
}

test('原生四角、格心、点位与两种底图使用同一边界', async () => {
    const h = await page();
    const features = new Map(geojson.features.map((e) => [e.properties.cell_id, e]));
    const marks = ['settlements', 'resources'].flatMap((name) =>
        JSON.parse(fs.readFileSync(path.join(root, 'data/gis/duchang_' + name + '.geojson'), 'utf8')).features);
    assert.equal(h.state.cells.length, features.size - 1);
    const expected = marks.map(({geometry}) => pointInReleaseRings(...geometry.coordinates));
    for (const gcj of [false, true]) {
        h.state.gcj = gcj;
        for (const cell of h.state.cells) {
            const coords = features.get(cell.id).geometry.coordinates[0].slice(0, 4);
            assert.deepEqual(Array.from(h.cellLatLngs(cell), (p) => Array.from(p)),
                coords.map(([x, y]) => Array.from(h.toMap(x, y))));
            assert.equal(h.locateCell(cell.lon, cell.lat)?.id, cell.id);
        }
        marks.forEach((m, i) => {
            const [lat, lng] = h.toMap(...m.geometry.coordinates);
            const w = h.fromMap({lat, lng});
            assert.equal(h.locateCell(w.lon, w.lat)?.id ?? null, expected[i]);
        });
    }
    assert.equal(h.locateCell(null, 29), null);
    assert.equal(h.locateCell(0, 0), null);
});

test('共边点按格号确定归属，点击不受绘制次序影响，点位事件不重复选格', async () => {
    const h = await page();
    const cell = h.state.cells.find((c) => h.state.cellByRowCol.has(`${c.row}:${c.col + 1}`));
    const east = h.state.cells[h.state.cellByRowCol.get(`${cell.row}:${cell.col + 1}`)];
    const [, ne, se] = cell.corners;
    const mx = (ne[0]+se[0])/2;
    const my = (ne[1]+se[1])/2;
    assert.equal(h.locateCell(mx, my).id, [cell.id, east.id].sort()[0]);
    for (const gcj of [false, true]) {
        h.state.gcj = gcj;
        for (const [dx, expected] of [[1e-6,east],[-1e-6,cell],[0,cell]]) {
            const [lat,lng] = h.toMap(mx+dx,my);
            h.selectAt({latlng:{lat,lng}});
            assert.equal(h.state.selected, expected.i);
        }
        const [lat,lng] = h.toMap(east.lon,east.lat);
        h.selectAt({latlng:{lat,lng}, propagatedFrom:{}});
        assert.equal(h.state.selected, cell.i);
        h.selectAt({latlng:{lat:0,lng:0}});
        assert.equal(h.state.selected, cell.i);
    }
});

test('统计热点的每条外缘都是同一批原生角的共边', async () => {
    const h = await page();
    h.state.gcj = false;
    const segmentKey = (p, q) => [p.join(','), q.join(',')].sort().join('|');
    const exterior = new Set();
    for (const c of h.state.cells.filter((c) => c.gi_bin > 0)) {
        const ring = h.cellLatLngs(c);
        ring.forEach((p, j) => {
            const k = segmentKey(p, ring[(j+1)%4]);
            if (exterior.has(k)) exterior.delete(k);
            else exterior.add(k);
        });
    }
    const segments = Object.values(h.hotspotSegments()).flat();
    assert.equal(segments.length, exterior.size);
    assert.deepEqual(new Set(segments.map((pq) => segmentKey(...pq))), exterior);
});

test('缺角、倒置、重号、掩膜冲突或高分缺级都不能以矩形或低风险代替', async () => {
    for (const change of [
        (g) => { delete g.geometry; },
        (g) => { g.geometry.coordinates[0].pop(); },
        (g) => { g.geometry.coordinates[0].reverse(); },
        (g) => { g.geometry.coordinates[0][2][0] = null; },
        (g) => { g.properties.center_lat_wgs84 = 0; },
        (g, b) => { b.cell_id[1] = b.cell_id[0]; },
        (g, b) => { b.scored[0] = 1 - b.scored[0]; },
        (g, b) => { b.level[b.scored.indexOf(1)] = null; }
    ]) {
        const geodata = structuredClone(geojson);
        const bench = structuredClone(workbench);
        change(geodata.features.find((f) => f.properties.feature_type === 'modis_cell'), bench.cells);
        const h = await page('', {geodata, bench, reject: true});
        assert.equal(h.ui.mapFallback.hidden, false);
        assert.equal(h.requests.length, 0);
        assert.match(h.ui.lede.textContent, /数据载入失败/);
    }
});

test('温度缺测时拒绝旧分，已同步停评时仍能单独查看其他格', async () => {
    const geodata = structuredClone(geojson);
    const bench = structuredClone(workbench);
    const i = bench.cells.scored.indexOf(1);
    const feature = geodata.features.find((f) => f.properties.cell_id === bench.cells.cell_id[i]);
    feature.properties.q3_lst_c_mean = null;
    await page('', {geodata, bench, reject: true});
    bench.cells.scored[i] = 0;
    for (const k of ['score','level','bivariate','gi_z','gi_bin','hazard_pct','exposure_pct','vulnerability_pct',
            'shade_deficit_pct','access_pct','built_pct','top_pct','top_pct_p05','top_pct_p95']) bench.cells[k][i] = null;
    const h = await page('', {geodata, bench});
    h.selectCell(i);
    assert.equal(h.ui.score.textContent, '—');
    assert.match(h.ui.levelChip.textContent, /温度缺测/);
    assert.ok(h.state.cells[h.state.selected].land);
    h.selectCell(bench.cells.scored.indexOf(1));
    assert.notEqual(h.ui.score.textContent, '—');
});

test('水域边界两侧分别按原精度显示，点位匹配屏蔽格只展示位置与停评原因', async () => {
    const h = await page();
    for (const c of h.state.cells.filter((cell) => Math.abs(cell.p.permanent_water_pct - 50) < 0.05)) {
        h.selectCell(c.i);
        assert.ok(h.ui.facts.textContent.includes(c.p.permanent_water_pct.toFixed(4) + '%'));
    }
    const wet = h.state.cells.find((c) => !c.land && c.p.positive_population_support);
    const data = poiPayload();
    Object.assign(data.villages[1], {cell_id: wet.id, lon_wgs84: wet.lon, lat_wgs84: wet.lat,
        risk_data_status: 'no_grid_data', static_level: null, static_score: null, priority_eligible: false});
    h.applyDaily(data);
    h.selectPoi('test:second', {pan: false});
    assert.equal(h.state.selected, wet.i);
    assert.match(h.ui.poiDetails.textContent, /水域占比/);
    assert.equal(h.ui.score.textContent, '—');
    assert.equal(h.ui.dailyChip.textContent, '—');
    assert.equal(h.priorityForDay().some((entry) => entry.id === 'test:second'), false);
});

test('占水一半的正人口格保留核查提示，其他缺人口格也不推定无人居住，临界值保留一位小数', async () => {
    const h = await page();
    const wet = h.state.cells.find((c) => !c.land && c.p.positive_population_support);
    const missing = h.state.cells.find((c) => c.land && !c.scored);
    h.selectCell(wet.i);
    assert.match(h.ui.scoreSub.textContent, /有人口模型值/);
    h.selectCell(missing.i);
    assert.match(h.ui.scoreSub.textContent, /无法确认/);
    const border = h.state.cells.filter((c) => c.scored && Math.floor(Math.round(c.score)/20) > c.level);
    assert.ok(border.length > 0);
    for (const c of border) {
        h.selectCell(c.i);
        assert.equal(h.ui.score.textContent, c.score.toFixed(1));
        assert.ok(Number(h.ui.score.textContent) < (c.level + 1)*20);
        assert.ok(h.tooltipFor(c, 'score').textContent.includes(c.score.toFixed(1)));
    }
});

function payload(options = {}) {
    const first = options.day?.date || '2026-09-27';
    const days = Array.from({length: 7}, (_, i) => ({
        date: new Date(Date.parse(first + 'T00:00:00Z') + i * 86400000).toISOString().slice(0, 10),
        level: 0, base_level: 0, label: '未达关注线', temperature_max: 30, temperature_min: 22,
        minimum_level: 0, maximum_level: 0, history_uncertain: false,
        escalated: false, hot_night: false, reasons: [], ...(i === 0 ? options.day : {})
    }));
    // 模拟点使用真实网格格心及对应发布分，不以合成分代替空间校验。
    const i = workbench.cells.level.indexOf(3);
    const id = workbench.cells.cell_id[i];
    const p = geojson.features.find((f) => f.properties.cell_id === id).properties;
    const v = {
        id: 'test:village', name: '测试村', township: '测试乡', lon_wgs84: p.center_lon_wgs84,
        lat_wgs84: p.center_lat_wgs84, cell_id: id, verification_status: 'publicly_listed',
        coordinate_system: 'WGS84', risk_data_status: 'available', potential_duplicate: false,
        static_level: 3, static_score: workbench.cells.score[i], daily_level: 0, reasons: [], priority_eligible: true
    };
    const issued = options.generated || '2026-09-27T04:00:00Z';
    const after = (mins) => new Date(Date.parse(issued) + mins * 60000).toISOString();
    const status = options.payload?.forecast_status || 'ok';
    const forecast_receipt = {
        provider: status === 'fallback' ? 'Open-Meteo' : status === 'demo' ? 'Demo' : 'QWeather',
        issued_at_utc: status === 'ok' ? after(-60) : null,
        fetched_at_utc: after(-1), valid_until_utc: after(19)
    };
    return {
        forecast_receipt, generated_at_utc: issued, forecast_status: 'ok',
        forecast_source: status === 'demo' ? '演示数据' : '和风天气 7 天预报', forecast_notice: '', hot_night_tmin_c: 26.5,
        days, priority: days.map(({date}) => ({date, villages: [v]})), villages: [v],
        cooling_resources: [{name: '测试避暑点', lon_wgs84: 116.2, lat_wgs84: 29.3}],
        action_cards: workbench.metadata.action_cards, ...options.payload
    };
}

const hotDay = {
    level: 3, base_level: 2, minimum_level: 3, maximum_level: 3, escalated: true,
    temperature_max: 36, temperature_min: 26.5, hot_night: true
};
const uncertain = {
    level: null, base_level: 2, minimum_level: 2, maximum_level: 3, history_uncertain: true,
    temperature_max: 35, temperature_min: 26.4
};

test('昼夜与人口对照的 24 个组合各自保留相同的 1,606 格，天气返回不改排名', async () => {
    const h = await page('?layer=compare', {comparison: true});
    const field = (id) => h.get('hrwCmp' + id);
    assert.equal(h.state.layer, 'compare');
    assert.equal(field('Shared').textContent, '29 / 100 格');
    const data = payload({day: hotDay});
    h.requests[0].resolve({ok: true, json: async () => data});
    await flush();
    assert.equal(h.state.layer, 'compare');
    assert.equal(h.currentHazard(), 3);
    const matches = {
        day: {reference: [7, 25, 82], surface: [6, 22, 78]},
        night: {reference: [6, 25, 81], surface: [8, 32, 91]},
        both: {reference: [8, 23, 81], surface: [7, 29, 81]},
        paired: {reference: [9, 31, 89], surface: [9, 31, 89]}
    };
    for (const [period, cases] of Object.entries(matches)) {
        for (const [context, shared] of Object.entries(cases)) {
            [50, 100, 200].forEach((k, j) => {
                field('Period').value = period;
                field('Context').value = context;
                field('Budget').value = String(k);
                field('Budget').listeners.change();
                assert.equal(field('Shared').textContent, shared[j] + ' / ' + k + ' 格');
                const sampling = field('Sampling');
                assert.equal(sampling.hidden, ['day', 'night'].includes(period));
                if (!sampling.hidden && context === 'surface' && k === 100) {
                    assert.match(sampling.textContent, /占比名单换了 20 格，估计量名单换了 15 格/);
                }
                const counts = {};
                h.state.cells.forEach((cell) => {
                    const fill = h.fillFor(cell, 'compare');
                    if (!cell.scored) {
                        assert.ok(fill.nodata || fill.water);
                        return;
                    }
                    counts[fill.color] = (counts[fill.color] || 0) + 1;
                });
                const buttons = field('Groups').children;
                assert.deepEqual(buttons.map((btn) => counts[btn.children[0].style.backgroundColor]),
                    [shared[j], k - shared[j], k - shared[j], 1606 - 2*k + shared[j]]);
            });
        }
    }
    h.printSheet();
    assert.equal(h.ui.printSheet.textContent, '');
    h.setLayer('daily');
    assert.equal(h.currentHazard(), 3);
    assert.equal(h.state.layer, 'daily');
    assert.match(h.ui.dailyChip.textContent, /级/);
});

test('点击占比与估计量组分别定位网格，混合水域和未入模格不借邻格数值', async () => {
    const h = await page('?layer=compare&period=unknown&k=3&context=unknown', {comparison: true});
    const node = (id) => h.get('hrwCmp' + id);
    node('Preset').listeners.click();
    assert.equal(node('Shared').textContent, '25 / 100 格');
    assert.match(node('Robust').textContent, /47 格/);
    node('Preset').listeners.click();
    const labels = ['共同入选', '仅占比入选', '仅估计量入选', '均未入选'];
    node('Groups').children.forEach((button, j) => {
        button.listeners.click();
        const i = h.state.selected;
        assert.ok(node('Peek').textContent.includes(labels[j]));
        assert.ok(h.tooltipFor(h.state.cells[i], 'compare').textContent.includes(node('Peek').textContent));
        button.listeners.click();
        assert.notEqual(h.state.selected, i);
    });
    const coastal = h.state.cells.find((cell) => cell.scored && cell.p.permanent_water_pct >= 20);
    h.selectCell(coastal.i);
    assert.match(node('Evidence').textContent, /水陆混合/);
    for (const c of h.state.cells.filter((cell) => !cell.scored)) {
        h.selectCell(c.i);
        assert.doesNotMatch(node('Evidence').textContent, /排名第|估计量口径|相对位置/);
        if (c.p.positive_population_support) assert.match(node('Peek').textContent, /有人口模型值/);
    }
});

for (const altered of ['grid', 'workbench', 'comparison', 'noCrypto']) {
    test('底图或对照包未通过核验时保留独立的逐日功能 · ' + altered, async () => {
        const h = await page('?layer=compare', {comparison: true, altered});
        assert.ok(h.get('hrwCmpResult').hidden);
        assert.match(h.get('hrwCmpStatus').textContent, /核实|暂停/);
        const cell = h.state.cells[h.state.selected];
        assert.ok(h.fillFor(cell, 'compare').nodata);
        h.applyDaily(payload());
        h.setLayer('daily');
        assert.equal(h.currentHazard(), 0);
        assert.equal(h.state.layer, 'daily');
        assert.doesNotMatch(h.ui.dailyChip.textContent, /不可判定/);
    });
}

test('首个预报晚到时不覆盖主动选中的地图位置和图层，未交互时保留点位链接', async () => {
    for (const search of ['?layer=compare&poi=test%3Avillage', '?layer=compare', '']) {
        const h = await page(search, {comparison: true});
        h.selectCell(500);
        h.setLayer('score');
        const data = poiPayload();
        Object.assign(data.days[0], hotDay, {base_level: 1, level: 2, temperature_max: 34, minimum_level: 2, maximum_level: 2});
        h.requests[0].resolve({ok: true, json: async () => data});
        await flush();
        assert.equal(h.state.selected, 500);
        assert.equal(h.state.selectedPoiId, null);
        assert.equal(h.state.layer, 'score');
        assert.equal(h.currentHazard(), 2);
    }
    const direct = await page('?layer=compare&poi=test%3Avillage', {comparison: true});
    direct.applyDaily(poiPayload());
    assert.equal(direct.state.selectedPoiId, 'test:village');
});

test('跨乡镇搜索返回逐日时保留所在网格和原筛选，只清出范围点位', async () => {
    for (const id of ['test:village', 'test:second']) {
        const h = await page('', {comparison: true});
        const data = poiPayload();
        h.applyDaily(data);
        h.setTownFilter(data.villages[0].township, false);
        h.setLayer('compare');
        await flush();
        h.ui.search.value = h.ui.searchOptions.children.find((option) => option.dataset.poiId === id).value;
        h.runSearch();
        const index = h.state.selected;
        assert.ok(index >= 0);
        assert.equal(h.state.selectedPoiId, id);
        h.setLayer('daily');
        assert.equal(h.state.townFilter, data.villages[0].township);
        assert.equal(h.state.selected, index);
        assert.equal(h.state.selectedPoiId, id === 'test:second' ? null : id);
        assert.equal(h.ui.search.value === '', id === 'test:second');
    }
});

test('地图组件不可用时关闭地图工具，仍可查阅网格对照', async () => {
    const h = await page('?layer=compare', {comparison: true});
    const {ui} = h;
    assert.equal(ui.basemapButtons.length, 3);
    for (const mode of ['score', 'compare']) {
        h.setLayer(mode);
        for (const button of [ui.measure, ui.swipe, ui.reset, ui.controlsToggle, ui.opacity, ...ui.basemapButtons]) {
            assert.equal(button.disabled, true);
        }
        ui.measure.listeners.click();
        ui.basemapButtons[1].listeners.click();
        assert.equal(Boolean(h.state.measuring), false);
    }
    assert.equal(h.get('hrwCmpShared').textContent, '29 / 100 格');
});

test('晚到的对照响应不能覆盖已经切回的工作台', async () => {
    const pending = {};
    const h = await page('', {comparison: true, pending});
    assert.equal(pending.resolve, undefined);
    h.setLayer('compare');
    h.setLayer('score');
    pending.resolve();
    await flush();
    assert.equal(h.state.layer, 'score');
    h.setLayer('compare');
    assert.equal(h.get('hrwCmpShared').textContent, '29 / 100 格');
});

function assertUnknown(h) {
    assert.equal(h.currentHazard(), null);
    if (h.state.daily?.days?.[h.state.dayIndex]?.history_uncertain) assert.match(h.ui.title.textContent, /预报 .+ °C/);
    else assert.equal(h.ui.title.textContent, unknown);
    assert.equal(h.ui.dailyChip.textContent, unknown);
    assert.match(h.ui.actionCard.textContent, /风险暂不可判定/);
    assert.doesNotMatch(h.ui.actionCard.textContent, /常规随访|0 级/);
    assert.doesNotMatch(h.ui.lede.textContent, /无高温|常规随访/);
    assert.equal(h.state.layer, 'score');
    assert.equal(h.ui.layerTabs[0].disabled, true);
    const cell = h.state.cells[h.state.selected];
    assert.equal(h.fillFor(cell, 'daily').nodata, true);
    assert.match(h.tooltipFor(cell, 'daily').textContent, /风险暂不可判定/);
    h.printSheet();
    assert.match(h.ui.printSheet.textContent, /风险暂不可判定/);
    assert.doesNotMatch(h.ui.printSheet.textContent, /常规随访|热危险 0 级|无高温/);
}

function addMarkerLayer(h) {
    const layer = () => ({items: [], clearLayers() { this.items = []; }, addLayer(item) { this.items.push(item); }});
    const marker = (position, options) => ({position, options, bindTooltip(text) { this.tooltip = text; return this; }, on() { return this; }, setStyle(style) { Object.assign(this.options, style); return this; }});
    h.window.L = {circleMarker: marker, marker, divIcon: (options) => options, polygon: () => ({addTo() { return this; }, remove() { this.removed = true; }})};
    h.state.map = {getZoom: () => 10, getBounds: () => ({contains: () => true}), latLngToContainerPoint: (position) => ({x: position[1] * 10000, y: position[0] * 10000})};
    for (const kind of ['villages', 'medical', 'candidates', 'cooling', 'poiLabels']) h.state.layers[kind] = layer();
    h.state.poiRenderer = {sharedCanvas: true};
}

test('首屏等待预报时不会闪出 0 级或常规随访行动卡', async () => {
    const h = await page('?layer=daily');
    assert.equal(h.currentHazard(), null);
    assert.equal(h.state.layer, 'score');
    assert.match(h.ui.actionCard.textContent, /风险暂不可判定/);
    assert.doesNotMatch(h.ui.actionCard.textContent, /0 级|常规随访/);
});

test('空预报保留村点与避暑点，同时清理全部天气判断和打印', async () => {
    const h = await page();
    addMarkerLayer(h);
    const data = payload({payload: {forecast_status: 'unavailable', forecast_notice: '天气源全部不可用', days: [], priority: []}});
    h.applyDaily(data);
    assertUnknown(h);
    assert.match(h.ui.forecastSource.textContent, /天气源全部不可用/);
    assert.equal(h.state.layers.villages.items.length, 1);
    assert.equal(h.state.layers.cooling.items.length, 1);
    assert.match(h.state.layers.villages.items[0].tooltip(), /风险暂不可判定/);
    assert.doesNotMatch(h.state.layers.villages.items[0].tooltip(), /当日 0 级/);
    assert.ok(h.ui.searchOptions.children.some((option) => option.value.startsWith('测试村 ·') && option.dataset.poiId === 'test:village'));
});

for (const [name, day] of [
    ['最高温缺失', {temperature_max: null}], ['最低温缺失', {temperature_min: undefined}],
    ['等级缺失', {level: undefined}], ['等级为文本', {level: '0'}], ['等级越界', {level: 5}],
    ['温度范围倒置', {temperature_min: 40}], ['日期过期', {date: '2026-09-26'}]
]) {
    test(`${name}不显示低风险`, async () => {
        const h = await page();
        h.applyDaily(payload({day}));
        assertUnknown(h);
        assert.match(h.ui.days.textContent, /风险暂不可判定/);
    });
}

test('请求失败后撤下旧结论，并保留已加载静态资源', async () => {
    const h = await page();
    h.applyDaily(payload());
    h.requests[0].reject(new Error('offline'));
    await flush();
    assertUnknown(h);
    assert.equal(h.state.daily.villages.length, 1);
    assert.equal(h.state.daily.cooling_resources.length, 1);
});

test('已核验的 0 级保持常规随访，缺少来源状态时不定级', async () => {
    const h = await page();
    const data = payload();
    h.applyDaily(data);
    assert.equal(h.currentHazard(), 0);
    assert.match(h.ui.dailyChip.textContent, /0 级/);
    assert.match(h.ui.actionCard.textContent, /常规随访/);
    assert.match(h.ui.lede.textContent, /未达本站/);
    assert.equal(h.ui.layerTabs[0].disabled, false);
    h.setLayer('daily');
    assert.equal(h.state.layer, 'daily');
    delete data.forecast_status;
    h.applyDaily(data);
    assertUnknown(h);
});

test('备用预报和演示数据在页面与打印中明确标记', async () => {
    const h = await page();
    h.applyDaily(payload({payload: {forecast_status: 'fallback', forecast_source: 'Open-Meteo（备用预报）', forecast_notice: '主预报暂不可用，已启用真实备用预报。'}}));
    assert.match(h.ui.forecastSource.textContent, /备用预报.*Open-Meteo.*主预报暂不可用/);
    h.printSheet();
    assert.match(h.ui.printSheet.textContent, /Open-Meteo.*主预报暂不可用/);
    h.applyDaily(payload({payload: {forecast_status: 'demo', forecast_notice: '此处为演示预报'}}));
    assert.match(h.ui.forecastSource.textContent, /演示数据，仅供演示/);
    for (const node of [h.ui.title, h.ui.lede, h.ui.dailyChip, h.ui.days, h.ui.actionCard]) assert.match(node.textContent, /演示/);
    h.printSheet();
    assert.match(h.ui.printSheet.textContent, /演示数据，仅供演示/);
});

test('首项为未来日期则整组不展示，包括未过期的明天', async () => {
    const h = await page();
    const data = payload({day: {date: '2026-09-28'}});
    h.applyDaily(data);
    assert.doesNotMatch(h.ui.days.textContent, /今天|°|9\/28/);
    assertUnknown(h);
});

test('跨午夜先撤下昨天判断再刷新，刷新前打印也不会带出旧行动卡', async () => {
    const h = await page();
    h.applyDaily(payload());
    h.advance('2026-09-27T16:01:00Z');
    h.printSheet();
    assert.doesNotMatch(h.ui.printSheet.textContent, /常规随访|热危险 0 级/);
    h.refreshAfterMidnight();
    assert.equal(h.requests.length, 2);
    assertUnknown(h);
    assert.doesNotMatch(h.ui.days.textContent, /今天/);
    h.requests[1].resolve({ok: true, json: async () => payload({day: {date: '2026-09-28'}, generated: '2026-09-27T16:01:00Z'})});
    await flush();
    assert.equal(h.currentHazard(), 0);
    assert.match(h.ui.metaDay.textContent, /今天 9\/28/);
    assert.match(h.ui.actionCard.textContent, /常规随访/);
});

test('null 日期项和错误来源状态按不可判定处理', async () => {
    const h = await page();
    h.applyDaily(payload({payload: {days: [null]}}));
    assertUnknown(h);
    h.applyDaily(payload({payload: {forecast_status: 'unavailable'}}));
    assertUnknown(h);
});

test('整批核对包括第七天、来源与有效期，出现矛盾不能只留下看似正常的第一天', async () => {
    const h = await page();
    const cases = [
        (d) => { delete d.forecast_receipt; },
        (d) => { d.forecast_receipt.provider = 'Demo'; },
        (d) => { d.forecast_source = '演示数据'; },
        (d) => { d.forecast_status = 'error'; },
        (d) => { d.days.pop(); },
        (d) => { d.days[6] = {...d.days[5]}; },
        (d) => { d.days[6].temperature_max = true; },
        (d) => { d.days[6].temperature_max = 66; },
        (d) => { d.days[1].temperature_max = 39; },
        (d) => { d.days[2].minimum_level = 3; },
        (d) => { d.days[3].history_uncertain = true; },
        (d) => { d.hot_night_tmin_c = null; },
        (d) => { d.forecast_receipt.fetched_at_utc = '2026-09-27T04:00:01Z'; },
        (d) => { d.forecast_receipt.valid_until_utc = '2026-09-27T04:00:00Z'; },
        (d) => { d.forecast_receipt.valid_until_utc = '2026-09-27T06:00:00Z'; },
        (d) => { d.forecast_receipt.issued_at_utc = '2026-09-26T15:59:59Z'; },
        (d) => { d.forecast_receipt.issued_at_utc = '2026-09-27T04:00:00Z'; },
        (d) => { d.generated_at_utc = '2026-09-27T04:00:00'; },
        (d) => { d.generated_at_utc = '2026-09-27T04:00:01Z'; }
    ];
    for (const alter of cases) {
        const data = payload();
        alter(data);
        h.applyDaily(data);
        assertUnknown(h);
        assert.doesNotMatch(h.ui.days.textContent, /30°|22°/);
        assert.equal(h.state.daily.days.length, 0);
        assert.equal(h.priorityForDay().length, 0);
    }
});

test('前期高温记录缺失时标出可能范围，但连续第三天能定级', async () => {
    const h = await page();
    const data = payload({day: uncertain});
    Object.assign(data.days[1], uncertain);
    Object.assign(data.days[2], hotDay, {temperature_min: 26.4, hot_night: false});
    h.applyDaily(data);
    assertUnknown(h);
    assert.match(h.ui.days.textContent, /35° \/ 26.4°/);
    for (const node of [h.ui.lede, h.ui.priorityNote, h.ui.printSheet]) assert.match(node.textContent, /2–3 级/);
    assert.match(h.ui.actionCard.textContent, /最热时段/);
    assert.equal(h.priorityForDay().length, 0);
    h.setDay(2);
    assert.equal(h.currentHazard(), 3);
    assert.equal(h.ui.printSheet.textContent, '');
    assert.match(h.ui.days.textContent, /连续高温/);
    assert.equal(h.priorityForDay()[0].daily_level, 4);
    // 榜首村网格被调为 4 级，县级照护参考仍采用 3 级。
    assert.match(h.ui.actionCard.textContent, /3 级/);
    assert.doesNotMatch(h.ui.actionCard.textContent, /4 级/);
    h.setDay(1);
    assertUnknown(h);
});

test('印刷和屏幕不把 32.9 度四舍五入为 33 度', async () => {
    const h = await page();
    const data = payload({day: {temperature_max: 32.9, temperature_min: 26.5, hot_night: true}});
    h.applyDaily(data);
    h.printSheet();
    for (const node of [h.ui.lede, h.ui.days, h.ui.printSheet]) assert.match(node.textContent, /32\.9/);
    assert.match(h.ui.printSheet.textContent, /最低 26\.5/);
    assert.equal(h.currentHazard(), 0);
    assert.match(h.ui.forecastSource.textContent, /北京时间.*12:19/);
});

test('跨午夜时即使正在看后天，也先撤下全部结论，更新后保留相同日期', async () => {
    const h = await page('?layer=daily&day=2');
    h.applyDaily(payload());
    assert.equal(h.state.dayIndex, 2);
    h.printSheet();
    assert.match(h.ui.printSheet.textContent, /9\/29/);
    h.advance('2026-09-27T16:01:00Z');
    h.refreshAfterMidnight();
    assert.equal(h.ui.printSheet.textContent, '');
    assertUnknown(h);
    const tomorrow = payload({day: {date: '2026-09-28'}, generated: '2026-09-27T16:01:00Z'});
    h.requests[1].resolve({ok: true, json: async () => tomorrow});
    await flush();
    assert.equal(h.state.dayIndex, 1);
    assert.match(h.ui.metaDay.textContent, /9\/29/);
});

test('缓存失效时撤下分级、打印和温度；刷新失败只允许有限次数自动重试', async () => {
    const h = await page();
    h.requests[0].resolve({ok: true, json: async () => payload()});
    await flush();
    h.advance('2026-09-27T04:19:00Z');
    assert.equal(h.currentHazard(), null);
    h.printSheet();
    assert.doesNotMatch(h.ui.printSheet.textContent, /热危险 0 级|常规随访/);
    h.refreshAfterMidnight();
    assertUnknown(h);
    const requests = h.requests;
    requests[1].reject(new Error('offline'));
    await flush();
    h.refreshAfterMidnight();
    assert.equal(requests.length, 2);
    for (const instant of ['04:20', '04:25']) {
        h.advance('2026-09-27T' + instant + ':00Z');
        h.refreshAfterMidnight();
        requests.at(-1).reject(new Error('offline'));
        await flush();
    }
    h.advance('2026-09-27T08:30:00Z');
    h.refreshAfterMidnight();
    assert.equal(requests.length, 4);
    assert.equal(h.ui.refresh.disabled, false);
    h.ui.refresh.listeners.click();
    requests[4].resolve({ok: true, json: async () => payload({generated: '2026-09-27T08:30:00Z'})});
    await flush();
    assert.equal(h.currentHazard(), 0);
});

test('请求乱序时只接收最后一批，不复用浏览器缓存', async () => {
    const h = await page();
    const earlier = h.requests[0];
    const res = h.loadDaily();
    assert.equal(earlier.init.signal.aborted, true);
    assert.equal(h.requests[1].init.cache, 'no-store');
    h.requests[1].resolve({ok: true, json: async () => payload({day: hotDay})});
    await res;
    assert.equal(h.currentHazard(), 3);
    earlier.resolve({ok: true, json: async () => payload()});
    await flush();
    assert.equal(h.currentHazard(), 3);
    assert.match(h.ui.days.textContent, /最低温高/);
});

test('村资料异常不遗留旧等级，不把上次村表混入本批巡访清单', async () => {
    const h = await page();
    const old = payload({day: hotDay});
    h.applyDaily(old);
    assert.equal(h.currentHazard(), 3);
    assert.equal(h.priorityForDay().length, 1);
    const data = payload({payload: {poi_coverage: [null], poi_metadata: {sources: [null]}, unmapped_resources: [null]}});
    delete data.villages;
    h.applyDaily(data);
    assert.equal(h.currentHazard(), 0);
    assert.equal(h.state.daily.villages.length, 1);
    assert.equal(h.priorityForDay().length, 0);
    assert.doesNotMatch(h.ui.actionCard.textContent, /3 级|4 级/);
    h.applyDaily({...old, villages: [null, ...old.villages]});
    assert.equal(h.priorityForDay().length, 0);
    h.applyDaily({...old, villages: [...old.villages, ...old.villages]});
    assert.equal(h.priorityForDay().length, 0);
    h.applyDaily({...old, villages: [{...old.villages[0], priority_eligible: null}]});
    assert.equal(h.priorityForDay().length, 0);
    h.applyDaily({...data, generated_at_utc: '2026-09-27T04:00:00.001Z'});
    assertUnknown(h);
    assert.match(h.ui.forecastSource.textContent, /核对设备/);
});

test('初次失败和到期重试保留日期与逐日意图，主动选择的静态层优先', async () => {
    const h = await page('?layer=daily&day=1');
    h.applyDaily(null);
    assertUnknown(h);
    h.applyDaily(payload());
    assert.equal(h.state.layer, 'daily');
    assert.equal(h.state.dayIndex, 1);
    h.applyDaily(null);
    assertUnknown(h);
    h.setLayer('score');
    h.applyDaily(payload());
    assert.equal(h.state.layer, 'score');
    assert.equal(h.state.dayIndex, 1);
});

test('正常 0–4 级组合矩阵保持不变', async () => {
    const h = await page();
    const expected = [[0, 0, 0, 0, 0], [1, 1, 1, 2, 2], [1, 1, 2, 3, 3], [2, 2, 3, 4, 4], [3, 3, 4, 4, 4]];
    expected.forEach((row, hazard) => row.forEach((level, staticLevel) => assert.equal(h.combineDailyLevel(hazard, staticLevel), level)));
});


function poiPayload() {
    const data = payload();
    const towns = workbench.townships.features.slice(0, 2).map((town) => town.properties.name_zh);
    const village = {...data.villages[0], name: '同名村', township: towns[0],
        population: null, elderly_ratio: null, source_url: 'https://www.geonames.org/123', source_label: 'GeoNames',
        coordinate_precision: 'approximate', settlement_level: 'unknown', verification_status: 'publicly_listed',
        source_updated_at: '2021-06-01', potential_duplicate: false};
    data.villages = [village, {...village, id: 'test:second', township: towns[1], lon_wgs84: village.lon_wgs84 + .0001}];
    data.priority[0].villages = [{...village, daily_level: 0, reasons: []}];
    data.priority[0].village_ids = ['test:village', 'test:second'];
    data.medical_pois = [{...village, id: 'medical:one', name: '真实来源医疗机构', source_url: 'https://www.openstreetmap.org/node/123'}];
    data.cooling_candidates = [{...village, id: 'candidate:one', name: '候选场所', cooling_status: 'candidate', open_hours: '08:00–18:00', has_ac: null, is_accessible: null}];
    data.cooling_resources = [];
    data.unmapped_resources = [{kind: 'medical', name: '官方列名医院', township_name: towns[1], address: '来源列名地址', source_url: 'https://example.org/directory', source_date: '2024-01-01', status: 'unmapped'}];
    data.poi_metadata = {coverage_note: '收录数量，不是完整覆盖率；零记录不表示无机构。', retrieved_at: '2026-09-27', sources: [{name: 'GeoNames', url: 'https://www.geonames.org/', license: 'CC BY 4.0'}]};
    return data;
}

test('24乡镇只比较收录数，待定位机构不上图、不混入医疗计数', async () => {
    const h = await page();
    h.applyDaily(poiPayload());
    assert.equal(h.ui.poiCoverageBody.children.length, 24);
    assert.match(h.ui.poiCoverageNote.textContent, /不是完整覆盖率/);
    assert.equal(h.state.poiById.size, 4);
    assert.match(h.ui.unmappedList.textContent, /官方列名医院.*坐标待核验，不上图、不计算距离/);
    assert.match(h.ui.poiCounts.textContent, /0已发布避暑资源 · 暂未收录/);
    assert.match(h.ui.poiSources.textContent, /不等于现场核验日期/);
});

test('同名跨乡点位以稳定ID选择；未知人口不显示成0', async () => {
    const h = await page();
    const data = poiPayload();
    data.villages.forEach((point) => { point.potential_duplicate = true; });
    h.applyDaily(data);
    h.ui.search.value = '同名村';
    h.runSearch();
    assert.equal(h.state.selectedPoiId, null);
    assert.match(h.ui.searchNote.textContent, /2 个同名或近似点/);
    const option = h.ui.searchOptions.children.find((item) => item.dataset.poiId === 'test:second');
    h.ui.search.value = option.value;
    h.runSearch();
    assert.equal(h.state.selectedPoiId, 'test:second');
    assert.match(h.ui.poiDetails.textContent, /人口待补充（未知）/);
    assert.match(h.ui.poiDetails.textContent, /行政村 \/ 自然村级别待核验/);
    assert.match(h.ui.poiDetails.textContent, /疑似同名点，暂不参与巡访排序，待核验/);
    assert.match(h.ui.poiDetails.textContent, /来源更新时间2021-06-01/);
    assert.doesNotMatch(h.ui.poiDetails.textContent, /人口0 人/);
});

test('村级同分不读未核验人口，旧榜单、重复编号和无效分数不能进入打印单', async () => {
    const h = await page();
    const data = poiPayload();
    data.villages = Array.from({length: 7}, (_, i) => ({
        ...data.villages[0], name: '同名点', id: 'site' + i,
        static_score: i < 6 ? data.villages[0].static_score : null, population: 1230 + i, elderly_ratio: .9,
        reasons: ['约 8888 位老人']
    }));
    data.priority[0].village_ids = ['test:village', 'medical:one', 'site6', 'site5', 'site5',
        'site4', 'site3', 'site2', 'site1', 'site0'];
    h.applyDaily(data);
    assert.deepEqual([...h.priorityForDay()].map((v) => v.id), ['site0', 'site1', 'site2', 'site3', 'site4']);
    h.selectPoi('site0', {pan: false});
    assert.doesNotMatch(h.ui.poiDetails.textContent, /1230|90.0%/);
    assert.match(h.ui.priorityNote.textContent, /另有 1 个点与第 5 位同分/);
    h.printSheet();
    assert.match(h.ui.printSheet.textContent, /另有 1 个点与第 5 位同分/);
    assert.doesNotMatch(h.ui.printSheet.textContent, /8888|估计老人/);
});

test('按乡镇筛选全量排序ID，能选出县级top5之外的村点', async () => {
    const h = await page();
    const data = poiPayload();
    h.applyDaily(data);
    h.setTownFilter(data.villages[1].township, false);
    const ranked = h.priorityForDay();
    assert.equal(ranked.length, 1);
    assert.equal(ranked[0].id, 'test:second');
    assert.equal(h.ui.poiList.children.length, 1);
    assert.match(h.ui.priorityList.textContent, /同名村/);
});

test('候选场所即使有来源营业时间，也不可列为已开放避暑点', async () => {
    const h = await page();
    h.applyDaily(poiPayload());
    h.selectPoi('candidate:one', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /开放情况待核实/);
    assert.match(h.ui.poiDetails.textContent, /尚不能作为已开放避暑点/);
    assert.match(h.ui.poiDetails.textContent, /空调待核实/);
    assert.doesNotMatch(h.ui.poiDetails.textContent, /来源记录无空调/);
    assert.equal(h.state.daily.cooling_resources.length, 0);
});

test('村点无网格数据时不伪造0级，实际机构无网格时清除旧分数', async () => {
    const h = await page();
    const data = poiPayload();
    data.villages[1] = {...data.villages[1], cell_id: null, static_level: null, static_score: null, risk_data_status: 'no_grid_data'};
    data.medical_pois[0].cell_id = null;
    h.applyDaily(data);
    h.selectPoi('test:second', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /网格数据缺失，仅供县级天气参考/);
    assert.equal(h.ui.dailyChip.textContent, unknown);
    assert.equal(h.ui.score.textContent, '—');
    h.selectPoi('medical:one', {pan: false});
    assert.equal(h.ui.score.textContent, '—');
});

test('点位来源只接受无凭据HTTP(S)链接', async () => {
    const h = await page();
    assert.equal(h.safeSourceUrl('javascript:alert(1)'), null);
    assert.equal(h.safeSourceUrl('https://user:pass@example.org/'), null);
    assert.equal(h.safeSourceUrl('https://www.geonames.org/123'), 'https://www.geonames.org/123');
    const data = poiPayload();
    data.villages[0].source_url = 'javascript:alert(1)';
    h.applyDaily(data);
    h.selectPoi('test:village', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /链接待补充/);
});

test('大量聚落复用canvas，低缩放无常驻标签，高缩放标签不超过40', async () => {
    const h = await page();
    const data = poiPayload();
    data.villages = Array.from({length: 700}, (_, i) => ({...data.villages[0], id: `many:${i}`, name: `聚落${i}`, lon_wgs84: 116 + i / 1000, lat_wgs84: 29 + i / 2000}));
    data.priority = [];
    addMarkerLayer(h);
    h.applyDaily(data);
    assert.equal(h.state.layers.villages.items.length, 700);
    assert.equal(h.state.layers.poiLabels.items.length, 0);
    assert.ok(h.state.layers.villages.items.every((marker) => marker.options.renderer === h.state.poiRenderer));
    h.state.map.getZoom = () => 14;
    h.renderPoiLabels();
    assert.ok(h.state.layers.poiLabels.items.length > 0);
    assert.ok(h.state.layers.poiLabels.items.length <= 40);
    assert.ok(h.state.layers.candidates.items[0].options.dashArray);
});

test('旧乡镇驻地改名为参考点，不能继续冒充卫生院', async () => {
    const h = await page();
    const old = workbench.facilities.find((point) => point.precision !== 'exact');
    const name = h.referenceName(old);
    assert.match(name, /驻地参考点/);
    assert.doesNotMatch(name, /医院|卫生院|医疗机构/);
});


test('恶意点名只渲染为文字，地图tooltip与局部标签转义HTML', async () => {
    const h = await page();
    const data = poiPayload();
    const name = '<img src=x onerror="globalThis.__unsafe=1">恶意名称';
    data.villages[0].name = name;
    data.priority = [];
    addMarkerLayer(h);
    h.applyDaily(data);
    const tooltip = h.state.poiMarkers.get('test:village').tooltip();
    assert.match(tooltip, /&lt;img/);
    assert.doesNotMatch(tooltip, /<img/);
    h.state.map.getZoom = () => 14;
    h.renderPoiLabels();
    const html = h.state.layers.poiLabels.items.map((marker) => marker.options.icon.html).join('');
    assert.match(html, /&lt;img/);
    assert.doesNotMatch(html, /<img/);
    h.state.map = null;
    h.selectPoi('test:village', {pan: false});
    assert.ok(h.ui.poiDetails.textContent.includes(name));
    assert.equal(h.ui.poiDetails.children[1].tagName, 'h2');
    assert.equal(h.ui.poiDetails.children[1].children.length, 0);
});

test('同ID刷新后重取网格，无网格、删除或移出筛选都清除旧评分和选择框', async () => {
    const h = await page();
    const data = poiPayload();
    data.priority = [];
    addMarkerLayer(h);
    h.applyDaily(data);
    h.selectPoi('test:village', {pan: false});
    assert.notEqual(h.ui.score.textContent, '—');
    const originalSelection = h.state.layers.selection;
    const otherCell = h.state.cells.find((cell) => cell.scored && cell.id !== data.villages[0].cell_id);
    // 只改 ID 时暂停，坐标、等级、分值同步更新后才恢复。
    data.villages[0] = {...data.villages[0], cell_id: otherCell.id};
    h.applyDaily(data);
    assert.equal(h.state.selected, -1);
    assert.equal(h.ui.score.textContent, '—');
    Object.assign(data.villages[0], {lon_wgs84: otherCell.lon, lat_wgs84: otherCell.lat,
        static_score: otherCell.score, static_level: otherCell.level});
    h.applyDaily(data);
    assert.equal(h.state.selected, h.state.cellById.get(otherCell.id));
    assert.equal(originalSelection.removed, true);
    data.villages[0] = {...data.villages[0], cell_id: null, static_level: null, risk_data_status: 'no_grid_data'};
    h.applyDaily(data);
    assert.equal(h.state.selected, -1);
    assert.equal(h.ui.score.textContent, '—');
    assert.equal(h.state.layers.selection.removed, true);
    data.villages = data.villages.filter((point) => point.id !== 'test:village');
    h.applyDaily(data);
    assert.equal(h.state.selectedPoiId, null);
    assert.equal(h.state.selected, -1);
    h.selectPoi('test:second', {pan: false});
    h.setTownFilter('不存在此乡', false);
    assert.equal(h.state.selectedPoiId, null);
    assert.equal(h.state.selected, -1);
    assert.equal(h.ui.score.textContent, '—');
});

test('从点位改选网格后清除旧点的橙色高亮', async () => {
    const h = await page();
    const data = poiPayload();
    data.priority = [];
    addMarkerLayer(h);
    h.applyDaily(data);
    h.selectPoi('test:village', {pan: false});
    const marker = h.state.poiMarkers.get('test:village');
    assert.equal(marker.options.radius, 8);
    h.selectCell(h.state.selected);
    assert.equal(h.state.selectedPoiId, null);
    assert.equal(marker.options.radius, 4.5);
});

test('历史地址日期和来源独立于近期列名资料，明确现址待核验', async () => {
    const h = await page();
    const data = poiPayload();
    Object.assign(data.unmapped_resources[0], {source_date: '2026-06-18', address_source_date: '2022-12-16',
        address_source_url: 'https://example.org/old-address', address_status: 'historical_address_unverified_current'});
    h.applyDaily(data);
    assert.match(h.ui.unmappedList.textContent, /历史地址：来源列名地址；现址待核验/);
    assert.match(h.ui.unmappedList.textContent, /地址资料日期：2022-12-16/);
    assert.match(h.ui.unmappedList.textContent, /列名资料日期：2026-06-18/);
    assert.ok(h.ui.unmappedList.children[0].children.some((node) => node.href === 'https://example.org/old-address'));
});

test('仅待定位目录存在无乡记录时也提供乡镇待核验筛选', async () => {
    const h = await page();
    const data = poiPayload();
    data.unmapped_resources[0].township_name = null;
    h.applyDaily(data);
    assert.ok(h.ui.townFilter.children.some((option) => option.value === '__unknown__'));
    h.setTownFilter('__unknown__', false);
    assert.match(h.ui.unmappedSummary.textContent, /（1）/);
    assert.match(h.ui.unmappedList.textContent, /官方列名医院/);
    assert.match(h.ui.poiListTitle.textContent, /（0）/);
});

test('坐标核验不代表开放，跨午夜断网后过期资源降为候选', async () => {
    const h = await page();
    const data = poiPayload();
    data.cooling_resources = [{...data.cooling_candidates[0], id: 'cooling:verified', name: '坐标核验资源',
        cooling_status: 'verified', verification_status: 'verified', valid_until: '2026-09-27'}];
    h.applyDaily(data);
    h.selectPoi('cooling:verified', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /已发布避暑资源/);
    assert.match(h.ui.poiDetails.textContent, /来源记录时段：08:00–18:00；当前开放情况待核实/);
    h.advance('2026-09-27T16:05:00Z');
    h.refreshAfterMidnight();
    assert.equal(h.state.poiById.get('cooling:verified').kind, 'candidates');
    h.applyDaily(null);
    assert.equal(h.state.poiById.get('cooling:verified').kind, 'candidates');
    assert.match(h.ui.poiDetails.textContent, /核验已过期，已降为候选/);
    assert.match(h.ui.poiCounts.textContent, /0已发布避暑资源 · 暂未收录/);
});


test('疑似同名或明确不具备条件的点保留地图，但不能通过排序fallback重入', async () => {
    const h = await page();
    const data = poiPayload();
    data.villages[0].potential_duplicate = true;
    data.villages[1].priority_eligible = false;
    data.villages[1].priority_exclusion_reason = '网格数据缺失';
    h.applyDaily(data);
    assert.equal(h.state.poiById.has('test:village'), true);
    assert.equal(h.priorityForDay().length, 0);
    delete data.priority[0].village_ids;
    h.applyDaily(data);
    assert.equal(h.priorityForDay().length, 0);
    h.selectPoi('test:village', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /疑似同名点，暂不参与巡访排序，待核验/);
    h.selectPoi('test:second', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /巡访排序网格数据缺失/);
});

function descendantNodes(node) {
    return [node, ...node.children.flatMap(descendantNodes)];
}

function historicalCoolingEvidence() {
    return {
        audience_hint: '户外劳动者，服务范围待确认',
        facilities_hint: '历史报道列有风扇、饮水机；未提供空调证据',
        source_date: '2024-08-14', official_source_date: '2025-07-18',
        official_source_url: 'https://example.org/official-cooling',
        coordinate_source_url: 'https://ditu.amap.com/place/TEST',
        coordinate_checked_at: '2026-09-27', source_label: 'amap-public',
        source_url: 'https://example.org/official-cooling',
        verification_note: '劳动者服务点，公众进入条件待核实',
        notes: ['历史设施不代表当前运行', '劳动者服务点，公众进入条件待核实'],
        current_opening_status: 'unknown', has_ac: null, is_accessible: null
    };
}

test('候选详情分别呈现劳动者服务对象、历史风扇证据和当前设施未知', async () => {
    const h = await page();
    const data = poiPayload();
    Object.assign(data.cooling_candidates[0], historicalCoolingEvidence());
    h.applyDaily(data);
    h.selectPoi('candidate:one', {pan: false});
    const text = h.ui.poiDetails.textContent;
    assert.match(text, /服务对象（历史资料）户外劳动者.*当前接待对象及进入条件待核实/);
    assert.match(text, /历史设施（不代表当前可用）历史报道列有风扇、饮水机；未提供空调证据/);
    assert.match(text, /服务\/设施资料日期2025-07-18/);
    assert.match(text, /坐标来源查询日期2026-09-27（资料查询，非现场核验）/);
    assert.match(text, /空调待核实/);
    assert.match(text, /当前开放情况待核实/);
    assert.match(text, /尚不能作为已开放避暑点/);
    assert.match(text, /资料补充说明历史设施不代表当前运行/);
    assert.equal(text.split('劳动者服务点，公众进入条件待核实').length - 1, 1);
    const links = descendantNodes(h.ui.poiDetails).filter((node) => node.tagName === 'a');
    assert.ok(links.some((link) => link.textContent === '官方服务报道来源' && link.href === 'https://example.org/official-cooling'));
    assert.ok(links.some((link) => link.textContent === '坐标来源 · 高德地图公开页面' && link.href === 'https://ditu.amap.com/place/TEST'));
});

test('待定位避暑目录保留服务限制、历史无空调资料、说明和独立证据日期', async () => {
    const h = await page();
    const data = poiPayload();
    Object.assign(data.unmapped_resources[0], historicalCoolingEvidence(), {
        kind: 'cooling', name: '劳动者驿站待定位', facilities_hint: '旧报道明确未配空调，仅有电风扇',
        official_source_date: null, coordinate_source_url: null, coordinate_checked_at: null
    });
    h.applyDaily(data);
    const text = h.ui.unmappedList.textContent;
    assert.match(text, /户外劳动者.*当前接待对象及进入条件待核实/);
    assert.match(text, /历史设施（不代表当前可用）：旧报道明确未配空调，仅有电风扇/);
    assert.match(text, /官方服务\/设施资料日期：2024-08-14；当前开放情况待核实/);
    assert.match(text, /核验说明：劳动者服务点，公众进入条件待核实/);
    assert.match(text, /资料补充说明：历史设施不代表当前运行/);
    assert.match(text, /坐标待核验，不上图、不计算距离/);
    const link = descendantNodes(h.ui.unmappedList).find((node) => node.tagName === 'a' && node.textContent === '官方服务报道来源');
    assert.equal(link.href, 'https://example.org/official-cooling');
    assert.equal(link.rel, 'noopener noreferrer');
});

test('新增资源证据只渲染文字，官方和坐标来源分别拦截危险URL', async () => {
    const h = await page();
    const data = poiPayload();
    const html = '<img src=x onerror="globalThis.__unsafe=1">';
    const evidence = {...historicalCoolingEvidence(), audience_hint: html, facilities_hint: html,
        notes: [html, null, {html}], verification_note: html,
        official_source_date: html, official_source_url: 'javascript:alert(1)',
        coordinate_source_url: 'https://user:pass@example.org/'};
    Object.assign(data.cooling_candidates[0], evidence);
    Object.assign(data.unmapped_resources[0], evidence);
    h.applyDaily(data);
    h.selectPoi('candidate:one', {pan: false});
    for (const container of [h.ui.poiDetails, h.ui.unmappedList]) {
        assert.ok(container.textContent.includes(html));
        const nodes = descendantNodes(container);
        assert.equal(nodes.some((node) => node.tagName === 'img'), false);
        assert.equal(nodes.some((node) => node.href && /javascript:|user:pass/.test(node.href)), false);
        assert.match(container.textContent, /官方服务报道来源（链接待补充）/);
        assert.match(container.textContent, /坐标来源.*（链接待补充）/);
        assert.doesNotMatch(container.textContent, /\[object Object\]/);
    }
});


function verifiedLocationEvidence() {
    return {
        location_verification_status: 'verified',
        location_verification_method: 'amap_poi_and_user_confirmation',
        location_verified_at: '2026-09-27', public_access_confirmation: 'user_confirmed',
        location_verification_note: '高德名称与坐标已核对；项目负责人确认地点真实、可前往。未现场核验，开放时间及空调等设施信息未提供。',
        open_hours: null, has_ac: null, is_accessible: null
    };
}

test('地点已核验独立于开放和设施核验，旧候选使用边界不变', async () => {
    const h = await page();
    addMarkerLayer(h);
    const data = poiPayload();
    data.cooling_candidates.push({...data.cooling_candidates[0], id: 'candidate:old'});
    Object.assign(data.cooling_candidates[0], verifiedLocationEvidence());
    h.applyDaily(data);
    h.selectPoi('candidate:one', {pan: false});
    const text = h.ui.poiDetails.textContent;
    assert.match(text, /核验状态地点已核验/);
    assert.match(text, /坐标精度高德设施点（平台坐标）/);
    assert.match(text, /高德名称与坐标已核对；项目负责人确认地点真实、可前往。未现场核验。/);
    assert.match(text, /地点核验日期2026-09-27/);
    assert.match(text, /开放时间未提供/);
    assert.match(text, /空调未知/);
    assert.match(text, /无障碍未知/);
    assert.match(text, /地点已核验，开放时间与纳凉设施信息待补充/);
    assert.doesNotMatch(text, /尚不能作为已开放避暑点/);
    assert.equal(h.state.poiById.get('candidate:one').kind, 'candidates');
    assert.equal(h.state.layers.cooling.items.length, 0);
    assert.match(h.state.poiMarkers.get('candidate:one').tooltip(), /地点已核验/);
    h.selectPoi('candidate:old', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /尚不能作为已开放避暑点/);
    assert.doesNotMatch(h.ui.poiDetails.textContent, /地点已核验/);
});

test('50处核验地点全部上候选层且能展开列表，不增加运营核验计数', async () => {
    const h = await page();
    addMarkerLayer(h);
    const data = poiPayload();
    const point = data.cooling_candidates[0];
    data.villages = []; data.medical_pois = [];
    data.cooling_candidates = Array.from({length: 50}, (_, index) => ({...point,
        ...verifiedLocationEvidence(), id: `location:${index}`, name: `地点${index}`,
        township: index < 25 ? point.township : workbench.townships.features[1].properties.name_zh}));
    h.applyDaily(data);
    assert.equal(h.state.layers.candidates.items.length, 50);
    assert.match(h.ui.poiCounts.textContent, /其中 50 地点已核验/);
    assert.match(h.ui.poiCounts.textContent, /0已发布避暑资源/);
    assert.equal(h.state.layers.cooling.items.length, 0);
    assert.equal(h.ui.poiList.children.length, 20);
    assert.equal(h.ui.poiMore.hidden, false);
    h.ui.poiMore.listeners.click();
    h.ui.poiMore.listeners.click();
    assert.equal(h.ui.poiList.children.length, 50);
    assert.equal(h.ui.poiMore.hidden, true);
    assert.match(h.ui.poiList.textContent, /地点49.*地点已核验/);
    h.selectPoi('location:49', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /地点49/);
    h.setTownFilter(point.township, false);
    assert.match(h.ui.poiCounts.textContent, /其中 25 地点已核验/);
    assert.equal(h.state.layers.candidates.items.length, 25);
});

test('地点核验说明仍通过文字节点输出，不能注入HTML', async () => {
    const h = await page();
    const data = poiPayload();
    const malicious = '<img src=x onerror="alert(1)">';
    Object.assign(data.cooling_candidates[0], verifiedLocationEvidence(), {
        location_verification_note: malicious, location_verified_at: malicious
    });
    h.applyDaily(data);
    h.selectPoi('candidate:one', {pan: false});
    assert.ok(h.ui.poiDetails.textContent.includes(malicious));
    assert.equal(descendantNodes(h.ui.poiDetails).some((node) => node.tagName === 'img'), false);
});


test('村点的坐标、来源、格号、等级和分值需同时吻合；过期表不能用于筛选或打印', async () => {
    const h = await page();
    const data = poiPayload();
    const origin = data.villages[0];
    data.priority[0].village_ids = [origin.id];
    h.applyDaily(data);
    assert.equal(h.priorityForDay().length, 1);
    for (const conflict of [
        {static_score: 91.1}, {static_level: 4}, {lon_wgs84: origin.lon_wgs84 + 0.2},
        {coordinate_system: 'GCJ-02'}, {cell_id: null}, {cell_id: '未知'},
        {risk_data_status: undefined}, {verification_status: 'pending'}, {verification_status: 'needs_review'}
    ]) {
        data.villages[0] = {...origin, ...conflict};
        h.applyDaily(data);
        assert.equal(h.priorityForDay().length, 0);
        h.selectPoi(origin.id);
        assert.equal(h.state.selected, -1);
        assert.equal(h.ui.score.textContent, '—');
        assert.match(h.ui.poiDetails.textContent, /对应关系待核对/);
        h.printSheet();
        assert.doesNotMatch(h.ui.printSheet.textContent, /同名村/);
    }
});

test('未来日的行动标题、预报与纸面核查单保持一致', async () => {
    const h = await page();
    h.applyDaily(payload());
    assert.match(h.ui.actionDate.textContent, /今天/);
    h.setDay(3);
    assert.match(h.ui.actionDate.textContent, /9\/30/);
    assert.doesNotMatch(h.ui.actionDate.textContent, /今天|今日/);
    h.printSheet();
    assert.match(h.ui.printSheet.textContent, /9\/30/);
    assert.match(h.ui.printSheet.textContent, /□ 待核实/);
    assert.doesNotMatch(h.ui.printSheet.textContent, /备注/);
});


test('明确的旧链接不跳至第一个网格或榜首，资料恢复后可重新匹配', async () => {
    for (const query of ['?layer=score&cell=missing', '?layer=compare&cell=missing&poi=old', '?poi=old']) {
        const h = await page(query, {comparison: true, keepSelection: true});
        h.applyDaily(poiPayload());
        assert.equal(h.state.selected, -1);
        assert.equal(h.state.selectedPoiId, null);
        assert.match(h.ui.searchNote.textContent, /未找到链接/);
        const url = new URL(h.window.location.href).searchParams;
        if (query.includes('cell')) assert.equal(url.get('cell'), 'missing');
        if (query.includes('poi')) assert.equal(url.get('poi'), 'old');
        h.selectCell(6);
        assert.equal(h.state.selected, 6);
        assert.doesNotMatch(h.ui.searchNote.textContent, /未找到链接/);
        const correct = new URL(h.window.location.href).searchParams;
        assert.equal(correct.get('cell'), h.state.cells[6].id);
        assert.equal(correct.has('poi'), false);
    }
    const h = await page('?poi=test%3Avillage', {keepSelection: true});
    h.applyDaily(null);
    assert.equal(h.state.selected, -1);
    h.applyDaily(poiPayload());
    assert.equal(h.state.selectedPoiId, 'test:village');
    const option = h.ui.searchOptions.children.find((x) => x.dataset.poiId === h.state.selectedPoiId);
    h.ui.search.value = option.value;
    h.selectCell(3);
    assert.equal(h.ui.search.value, '');
});

test('可核对但内容发生变化的底图和分值暂停加载', async () => {
    for (const changed of ['grid', 'workbench']) {
        const h = await page('', {comparison: true, changed, reject: true});
        assert.equal(h.requests.length, 0);
    }
    const i = workbench.cells.scored.indexOf(1);
    const bench = structuredClone(workbench);
    bench.cells.level[i] = (bench.cells.level[i] + 1) % 5;
    await page('', {bench, reject: true});
    for (const key of ['built_up_pct', 'tree_cover_pct']) {
        const geodata = structuredClone(geojson);
        geodata.features.find((f) => f.properties.cell_id === workbench.cells.cell_id[i]).properties[key] = 101;
        await page('', {geodata, reject: true});
    }
});

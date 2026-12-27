'use strict';

// 在最小 DOM 中执行真实工作台脚本，检验用户能看到的风险状态而非源码片段。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createHash} = require('node:crypto');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const root = path.resolve(__dirname, '..');
const geometryScript = fs.readFileSync(path.join(root, 'static/js/heat-grid-geometry.js'), 'utf8');
const gridScript = fs.readFileSync(path.join(root, 'static/js/heat-risk-grid.js'), 'utf8');
const script = fs.readFileSync(path.join(root, 'static/js/heat-risk-workbench.js'), 'utf8');
const geometryName = 'duchang_heat_exposure_cells.geojson';
const geometryUrl = '/static/data/gis/' + geometryName + '?v=123';
const geometryBytes = fs.readFileSync(path.join(root, 'static/data/gis/duchang_heat_exposure_cells.geojson'));
const geojson = JSON.parse(geometryBytes);
const geometryDigest = createHash('sha256').update(geometryBytes).digest();
const workbench = JSON.parse(fs.readFileSync(path.join(root, 'static/data/gis/duchang_heat_risk_workbench.json'), 'utf8'));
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
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

const dailyLevels = [[0, 0, 0, 0, 0], [1, 1, 1, 2, 2], [1, 1, 2, 3, 3], [2, 2, 3, 4, 4], [3, 3, 4, 4, 4]];

async function page(search = '', {matrix = JSON.stringify(dailyLevels), grid = geojson, scores = workbench, withGrid = true, requestType = Request, expectFailure = false} = {}) {
    const digest = grid === geojson ? geometryDigest : createHash('sha256').update(JSON.stringify(grid)).digest();
    if (grid !== geojson) {
        // 合成格网可能刚改过坐标或行序，按送给页面的最终内容生成匹配清单。
        const inputs = [{logical_name: geometryName, sha256: digest.toString('hex')}];
        scores = {...scores, metadata: {...scores.metadata, input_fingerprints: inputs}};
    }
    const expectedIntegrity = 'sha256-' + digest.toString('base64');
    let requestedIntegrity;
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
    getElement('heatRiskWorkbench').dataset = {geojsonUrl: geometryUrl, workbenchUrl: 'workbench', dailyUrl: 'daily', dailyLevels: matrix};
    getElement('hrwMetaDay').textContent = '预报载入中';
    const document = {
        getElementById: getElement,
        createElement: (tag) => new Element(tag),
        createTextNode: (text) => { const node = new Element('#text'); node.textContent = text; return node; },
        querySelectorAll: (selector) => selector.includes('#hrwLayerTabs') ? buttons : [],
        addEventListener() {}
    };
    let now = Date.parse('2026-09-27T04:00:00Z');
    class TestDate extends Date {
        constructor(...args) { super(...(args.length ? args : [now])); }
        static now() { return now; }
    }
    const requests = [];
    const errors = [];
    const listeners = {};
    const window = {
        location: {search, href: `https://weather.example/heat-exposure-gis${search}`},
        history: {replaceState() {}},
        matchMedia: () => ({matches: false}),
        addEventListener(name, callback) { listeners[name] = callback; },
        setInterval() {}, setTimeout() {},
        focus() { listeners.focus(); },
        print() { listeners.beforeprint?.(); }
    };
    const context = vm.createContext({
        document, window, URL, URLSearchParams, Intl, btoa, Request: requestType, Date: TestDate,
        console: {error: (...args) => errors.push(args)},
        fetch: (url, options) => {
            if (url === geometryUrl) {
                requestedIntegrity = options?.integrity;
                if (requestedIntegrity && requestedIntegrity !== expectedIntegrity) {
                    return Promise.reject(new TypeError('合成底图指纹不符'));
                }
                return Promise.resolve({ok: true, json: async () => grid});
            }
            if (url === 'workbench') return Promise.resolve({ok: true, json: async () => scores});
            return new Promise((resolve, reject) => requests.push({resolve, reject}));
        }
    });
    // 仅测试运行时暴露闭包；业务文件不添加测试开关，也不重写风险算法。
    const exposed = script.replace('    const initialParams =', '    globalThis.hrw = {state, ui, applyDaily, currentHazard, setDay, setLayer, renderVillages, fillFor, tooltipFor, combineDailyLevel, selectPoi, runSearch, setTownFilter, priorityForDay, renderPoiLabels, safeSourceUrl, referenceName, selectCell};\n    const initialParams =');
    vm.runInContext(geometryScript, context, {filename: 'heat-grid-geometry.js'});
    if (withGrid) vm.runInContext(gridScript, context, {filename: 'heat-risk-grid.js'});
    vm.runInContext(exposed, context, {filename: 'heat-risk-workbench.js'});
    await flush();
    if (expectFailure) {
        assert.deepEqual(errors, [['热风险工作台初始化失败']]);
        assert.equal(requests.length, 0);
        assert.equal(context.hrw.ui.mapFallback.hidden, false);
        assert.match(context.hrw.ui.lede.textContent, /工作台数据载入失败/);
        assert.equal(context.hrw.ui.metaDay.textContent, '预报不可用');
        assert.equal(context.hrw.ui.mapLoading.hidden, true);
        assert.equal(context.hrw.ui.mapFallback.textContent, context.hrw.ui.lede.textContent);
        assert.equal(context.hrw.ui.map.hidden, true);
        assert.equal(context.hrw.ui.matrixBody.children.length, 0);
        assert.equal(context.hrw.state.meta, null);
        assert.equal(context.hrw.state.dailyLevels, null);
        assert.equal(context.hrw.state.cells.length, 0);
        assert.equal(context.hrw.state.cellById.size, 0);
        assert.equal(context.hrw.state.cellByRowCol.size, 0);
        return;
    }
    assert.deepEqual(errors, [], '脚本初始化不应异常');
    assert.equal(requestedIntegrity, expectedIntegrity);
    assert.equal(requests.length, 1, '应完成静态数据初始化并请求逐日预报');
    const api = context.hrw;
    api.state.selected = api.state.cells.findIndex((cell) => cell.scored);
    return {...api, requests, window, advance: (value) => { now = Date.parse(value); }};
}

function payload(options = {}) {
    const day = {
        date: '2026-09-27', level: 0, label: '较低', temperature_max: 30, temperature_min: 22,
        escalated: false, hot_night: false, reasons: [], ...options.day
    };
    const village = {
        id: 'test:village', name: '测试村', township: '测试乡', lon_wgs84: 116.2, lat_wgs84: 29.3,
        static_level: 3, static_score: 65, daily_level: day.level === 0 ? 0 : Math.min(day.level + 1, 4), reasons: []
    };
    return {
        forecast_status: 'ok', forecast_source: '和风天气 7 天预报', forecast_notice: '', hot_night_tmin_c: 26,
        days: [day], priority: [{date: day.date, villages: [village]}], villages: [village],
        cooling_resources: [{name: '测试避暑点', lon_wgs84: 116.2, lat_wgs84: 29.3}],
        action_cards: workbench.metadata.action_cards, ...options.payload
    };
}

function assertUnknown(h) {
    assert.equal(h.currentHazard(), null);
    assert.equal(h.ui.title.textContent, unknown);
    assert.equal(h.ui.dailyChip.textContent, unknown);
    assert.match(h.ui.actionCard.textContent, /风险暂不可判定/);
    assert.doesNotMatch(h.ui.actionCard.textContent, /常规随访|0 级/);
    assert.doesNotMatch(h.ui.lede.textContent, /无高温|常规随访/);
    assert.equal(h.state.layer, 'score');
    assert.equal(h.ui.layerTabs[0].disabled, true);
    const cell = h.state.cells[h.state.selected];
    assert.equal(h.fillFor(cell, 'daily').nodata, true);
    assert.match(h.tooltipFor(cell, 'daily').textContent, /风险暂不可判定/);
    h.ui.print.listeners.click();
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

test('真实 0 级保持无高温与常规随访，旧版有效 payload 仍兼容', async () => {
    const h = await page();
    const data = payload();
    delete data.forecast_status;
    h.applyDaily(data);
    assert.equal(h.currentHazard(), 0);
    assert.match(h.ui.dailyChip.textContent, /0 级/);
    assert.match(h.ui.actionCard.textContent, /常规随访/);
    assert.match(h.ui.lede.textContent, /无高温/);
    assert.equal(h.ui.layerTabs[0].disabled, false);
    h.setLayer('daily');
    assert.equal(h.state.layer, 'daily');
});

test('无高温日仅对静态分有效的首位村点标示最高分，保留零分', async () => {
    const h = await page();
    function showScore(score) {
        const data = payload();
        data.villages[0].static_score = score;
        if (score === 0) data.villages[0].static_level = 0;
        h.applyDaily(data);
        return h.ui.lede.textContent;
    }
    for (const [score, displayed] of [[65, 65], [0, 0], [100, 100], [64.6, 65]]) {
        assert.ok(showScore(score).includes(`静态风险最高的已收录聚落点：测试村（综合分 ${displayed}）。`));
    }
    for (const score of [null, undefined, '0', false, NaN, Infinity, -1, 100.1]) {
        assert.match(showScore(score), /都昌无高温.*按常规随访。$/);
        assert.match(h.ui.priorityList.textContent, /测试村/);
    }
});

test('备用预报和演示数据在页面与打印中明确标记', async () => {
    const h = await page();
    h.applyDaily(payload({payload: {forecast_status: 'fallback', forecast_source: 'Open-Meteo（备用预报）', forecast_notice: '主预报暂不可用，已启用真实备用预报。'}}));
    assert.match(h.ui.forecastSource.textContent, /备用预报.*Open-Meteo.*主预报暂不可用/);
    h.ui.print.listeners.click();
    assert.match(h.ui.printSheet.textContent, /Open-Meteo.*主预报暂不可用/);
    h.applyDaily(payload({payload: {forecast_status: 'demo', forecast_notice: '此处为演示预报'}}));
    assert.match(h.ui.forecastSource.textContent, /演示数据，仅供演示/);
    for (const node of [h.ui.title, h.ui.lede, h.ui.dailyChip, h.ui.days, h.ui.actionCard]) assert.match(node.textContent, /演示/);
    h.ui.print.listeners.click();
    assert.match(h.ui.printSheet.textContent, /演示数据，仅供演示/);
});

test('首项是未来日期时不能称今天，切换到缺损日期撤下结论', async () => {
    const h = await page();
    const data = payload({day: {date: '2026-09-28'}});
    data.days.push({...data.days[0], date: '2026-09-29', level: null});
    h.applyDaily(data);
    assert.doesNotMatch(h.ui.days.children[0].textContent, /今天/);
    assert.match(h.ui.metaDay.textContent, /9\/28/);
    assert.doesNotMatch(h.ui.title.textContent, /今天/);
    h.setLayer('daily');
    h.setDay(1);
    assertUnknown(h);
});

test('跨午夜先撤下昨天判断再刷新，刷新前打印也不会带出旧行动卡', async () => {
    const h = await page();
    h.applyDaily(payload());
    h.advance('2026-09-27T16:01:00Z');
    h.ui.print.listeners.click();
    assert.doesNotMatch(h.ui.printSheet.textContent, /常规随访|热危险 0 级/);
    assert.equal(h.ui.layerTabs[0].disabled, true);
    assert.doesNotMatch(h.ui.priorityList.textContent, /测试村/);
    h.window.focus();
    assert.equal(h.requests.length, 2);
    assertUnknown(h);
    assert.doesNotMatch(h.ui.days.textContent, /今天/);
    h.requests[1].resolve({ok: true, json: async () => payload({day: {date: '2026-09-28'}})});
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

test('正常 0–4 级组合矩阵保持不变', async () => {
    const h = await page();
    dailyLevels.forEach((row, hazard) => row.forEach((level, staticLevel) => assert.equal(h.combineDailyLevel(hazard, staticLevel), level)));
});


test('服务端矩阵决定说明表、格网颜色及详情显示', async () => {
    // 刻意换成另一组合法的等级。脚本自行重算或把行列读反均会失败。
    const alternate = dailyLevels.map(row => [...row]);
    alternate[2][1] = 4;
    const h = await page('', {matrix: JSON.stringify(alternate)});
    assert.equal(h.combineDailyLevel(2, 1), 4);
    assert.equal(h.ui.matrixBody.children[2].children[1].textContent, '4 级');
    h.applyDaily(payload({day: {level: 2}}));
    const cell = h.state.cells.find(item => item.land && item.scored && item.level === 1);
    assert.equal(h.fillFor(cell, 'daily').color, workbench.metadata.score_method.levels[4].color);
    assert.match(h.tooltipFor(cell, 'daily').textContent, /当日 4 级/);
});

test('缺失、缺行、错列和越界矩阵均停止呈现风险', async () => {
    for (const matrix of ['', '{', 'null', '[]', JSON.stringify(dailyLevels.slice(1)),
        JSON.stringify([[0], ...dailyLevels.slice(1)]), JSON.stringify(dailyLevels).replace('0', '5'),
        JSON.stringify(dailyLevels).replace('0', '"0"')]) {
        await page('', {matrix, expectFailure: true});
    }
});

test('底图来源缺失、多义、格式错误或不同版时不发布网格和巡访清单', async () => {
    const entry = {logical_name: geometryName, sha256: geometryDigest.toString('hex')};
    for (const inputs of [undefined, {}, [], [entry, entry], [{...entry, logical_name: 'other.geojson'}],
        [{...entry, sha256: 'g'.repeat(64)}], [{...entry, sha256: 'a'.repeat(63)}], [{...entry, sha256: '0'.repeat(64)}]]) {
        const scores = {...workbench, metadata: {...workbench.metadata, input_fingerprints: inputs}};
        await page('', {scores, expectFailure: true});
    }
});

test('未评分的空等级可正常加载，已评分格缺失等级时不显示推测结果', async () => {
    const level = [...workbench.cells.level];
    level[workbench.cells.scored.indexOf(1)] = null;
    const scores = {...workbench, cells: {...workbench.cells, level}};
    await page('', {scores, expectFailure: true});
});

function twoCellGrid(geometryIds, scoreIds) {
    const shapes = geojson.features.filter(feature => feature.properties.feature_type === 'modis_cell');
    const boundary = geojson.features.find(feature => feature.properties.feature_type === 'study_boundary');
    const features = geometryIds.map((id, i) => ({
        ...shapes[i], properties: {...shapes[i].properties, cell_id: id},
    }));
    const cells = Object.fromEntries(Object.entries(workbench.cells).map(([key, values]) => [key, values.slice(0, scoreIds.length)]));
    Object.assign(cells, {cell_id: scoreIds, land: [1, 1], scored: [1, 1], level: [3, 1], score: [70, 30]});
    return {grid: {...geojson, features: [boundary, ...features]}, scores: {...workbench, cells}};
}

test('网格装配独立于页面，每次返回本批次的索引和按评分顺序排列的网格', () => {
    const window = {};
    const context = vm.createContext({window});
    vm.runInContext(geometryScript, context);
    vm.runInContext(gridScript, context);
    const {prepareGrid} = window.heatRiskGrid;
    const {grid, scores} = twoCellGrid(['A', 'B'], ['B', 'A']);
    const first = prepareGrid(grid, scores, dailyLevels);
    const next = prepareGrid(grid, scores, dailyLevels);
    assert.deepEqual(Array.from(first.cells, cell => [cell.id, cell.i, cell.score]), [['B', 0, 70], ['A', 1, 30]]);
    assert.equal(first.boundary, grid.features[0]);
    assert.equal(first.cells[0].p, grid.features[2].properties);
    assert.deepEqual(Array.from(first.cellByRowCol.values()), [0, 1]);
    first.cellById.clear();
    assert.equal(next.cellById.get('B'), 0);
    assert.equal(next.cellById.get('A'), 1);
});

test('客户端不支持请求完整性校验时退出加载，不请求逐日数据', async () => {
    await page('', {requestType: class RequestWithoutIntegrity {}, expectFailure: true});
});

test('没有数组 flatMap 方法时仍能按网格核对巡访榜单', async () => {
    const h = await page();
    const data = payload({day: {level: 2}});
    data.priority.flatMap = undefined;
    h.applyDaily(data);
    assert.equal(h.priorityForDay()[0].daily_level, 3);
});

test('缺少网格装配脚本时显示固定提示且不请求逐日数据', async () => {
    await page('', {withGrid: false, expectFailure: true});
});

test('几何与评分的网格 ID 必须完整唯一且两边一一对应', async () => {
    for (const [geometryIds, scoreIds] of [
        [['A', 'B'], ['A', 'A']], [['A', 'A'], ['A', 'B']], [['A', 'A'], ['A', 'A']],
        [['A', 'B'], ['A', 'C']], [['A', 'B'], ['A']], [['A'], ['A', 'B']], [[], []],
        ...[undefined, null, '', '   ', 5, '\u0085', '\u001c', '\u001d', '\u001e', '\u001f', ' \ufeff\u0085']
            .map(id => [['A', id], ['A', id]]),
    ]) {
        await page('', {...twoCellGrid(geometryIds, scoreIds), expectFailure: true});
    }
});

test('评分与几何顺序相反时按网格 ID 关联分数、位置和索引', async () => {
    const fixture = twoCellGrid(['A', 'B'], ['B', 'A']);
    const h = await page('', fixture);
    assert.equal(h.state.cells.length, 2);
    for (const [id, index, shape, score] of [['B', 0, 2, 70], ['A', 1, 1, 30]]) {
        const p = fixture.grid.features[shape].properties;
        const cell = h.state.cells[index];
        assert.equal(h.state.cellById.get(id), index);
        assert.equal(h.state.cellByRowCol.get(`${p.modis_row_0based}:${p.modis_col_0based}`), index);
        assert.equal(cell.id, id);
        assert.equal(cell.lon, p.center_lon_wgs84);
        assert.equal(cell.lat, p.center_lat_wgs84);
        assert.equal(cell.score, score);
    }
});

test('网格中心经纬缺失、错型、非有限或越界时整批停止初始化', async () => {
    for (const [axis, limit] of [['center_lon_wgs84', 180], ['center_lat_wgs84', 90]]) {
        for (const value of [undefined, null, '29.3', false, NaN, Infinity, -Infinity, limit + 0.01, -limit - 0.01]) {
            const fixture = twoCellGrid(['A', 'B'], ['A', 'B']);
            fixture.grid.features[2].properties[axis] = value;
            await page('?cell=B', {...fixture, expectFailure: true});
        }
    }
});

test('网格中心的零度经纬可作为数字用于详情和制图', async () => {
    const fixture = twoCellGrid(['A', 'B'], ['A', 'B']);
    Object.assign(fixture.grid.features[2].properties, {center_lon_wgs84: 0, center_lat_wgs84: 0});
    const h = await page('?cell=B', fixture);
    const cell = h.state.cells[h.state.cellById.get('B')];
    assert.equal(cell.lon, 0);
    assert.equal(cell.lat, 0);
    assert.ok(cell.west < 0 && cell.east > 0 && cell.south < 0 && cell.north > 0);
    assert.match(h.ui.coords.textContent, /0\.00000°E · 0\.00000°N/);
});

test('正交网格的球半径与分辨率必须能生成可绘制的非零面积', async () => {
    const fixture = twoCellGrid(['A', 'B'], ['A', 'B']);
    const {metadata} = fixture.grid;
    for (const field of ['native_nominal_resolution_m', 'native_sphere_radius_m']) {
        for (const value of [null, '1', false, 0, -1, NaN, Infinity, Number.MIN_VALUE, Number.MAX_VALUE]) {
            const spatial_definition = {...metadata.spatial_definition, [field]: value};
            const grid = {...fixture.grid, metadata: {...metadata, spatial_definition}};
            await page('', {grid, scores: fixture.scores, expectFailure: true});
        }
    }
});

test('正交网格在极点及跨极点时停止初始化', async () => {
    for (const lat of [-90, 90, -89.999, 89.999]) {
        const fixture = twoCellGrid(['A', 'B'], ['A', 'B']);
        fixture.grid.features[2].properties.center_lat_wgs84 = lat;
        await page('?cell=B', {...fixture, expectFailure: true});
    }
});

function poiPayload() {
    const data = payload();
    const towns = workbench.townships.features.slice(0, 2).map((town) => town.properties.name_zh);
    const scored = workbench.cells.scored.findIndex(Boolean);
    const village = {...data.villages[0], name: '同名村', township: towns[0], cell_id: workbench.cells.cell_id[scored],
        static_level: workbench.cells.level[scored], static_score: workbench.cells.score[scored],
        population: null, elderly_ratio: null, source_url: 'https://www.geonames.org/123', source_label: 'GeoNames',
        coordinate_precision: 'approximate', settlement_level: 'unknown', verification_status: 'unverified',
        source_updated_at: '2021-06-01', potential_duplicate: false};
    data.villages = [village, {...village, id: 'test:second', township: towns[1], lon_wgs84: 116.25}];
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
    assert.match(h.ui.poiCounts.textContent, /0已发布的避暑地点 · 暂未收录/);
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

test('每次刷新只遍历到第五个合格村，标题、清单和打印顺序一致', async () => {
    const h = await page();
    const data = payload();
    data.villages = Array.from({length: 30}, (_, i) => ({
        ...data.villages[0], id: 'test:' + i, name: '村点' + i,
    }));
    data.villages[0].potential_duplicate = true;
    data.villages[1].static_level = null;
    data.villages[2].priority_eligible = false;
    data.villages[3].risk_data_status = 'no_grid_data';
    data.villages[4].township = '外乡';
    data.priority[0].villages = data.villages.slice(0, 5);
    let reads = 0;
    data.priority[0].village_ids = new Proxy(data.villages.map((v) => v.id), {
        get(ids, key) {
            if (typeof key === 'string' && /^[0-9]+$/.test(key)) reads++;
            return ids[key];
        },
    });
    h.applyDaily(data);
    assert.equal(reads, 9);
    for (const refresh of [() => h.setTownFilter('测试乡', false), () => h.setDay(0), () => h.applyDaily(data)]) {
        reads = 0;
        refresh();
        assert.equal(reads, 10);
        assert.equal(h.ui.priorityList.children.length, 5);
        assert.match(h.ui.priorityList.children[0].textContent, /村点5/);
        assert.match(h.ui.lede.textContent, /村点5/);
    }
    reads = 0;
    h.ui.print.listeners.click();
    assert.equal(reads, 10);
    assert.match(h.ui.printSheet.textContent, /村点5.*村点9/);
    assert.doesNotMatch(h.ui.printSheet.textContent, /村点4|村点10/);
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
    assert.match(h.ui.poiDetails.textContent, /尚不能作为已开放的避暑地点/);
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

test('目录或榜单与本地格矛盾时只撤下该村评分和旧榜理由', async () => {
    for (const [catalogChanges, rankChanges, land, scored] of [
        [{cell_id: null}, {}, 1, 1], [{}, {cell_id: '不存在'}, 1, 1],
        [{static_level: 4}, {}, 1, 1], [{}, {static_score: 65.4}, 1, 1],
        [{}, {cell_id: 'B', static_level: 1, static_score: 0}, 1, 1],
        [{}, {}, 0, 1], [{}, {}, 1, 0],
    ]) {
        const fixture = twoCellGrid(['A', 'B'], ['A', 'B']);
        Object.assign(fixture.scores.cells, {land: [land, 1], scored: [scored, 1], score: [65.1, 0]});
        const h = await page('', fixture);
        addMarkerLayer(h);
        const data = payload({day: {level: 2}});
        const target = {...data.villages[0], name: '异常村', cell_id: 'A', static_score: 65.1};
        delete target.reasons;
        const good = {...target, id: 'good', name: '正常村', cell_id: 'B', static_level: 1, static_score: 0};
        data.villages = [{...target, ...catalogChanges}, good];
        data.priority[0].villages = [{...target, reasons: ['旧榜热点理由'], ...rankChanges}, good];
        data.priority[0].village_ids = [target.id, good.id];
        h.applyDaily(data);
        assert.equal(h.currentHazard(), 2);
        assert.equal(h.state.daily.cooling_resources.length, 1);
        assert.deepEqual(Array.from(h.priorityForDay(), v => v.id), [good.id]);
        assert.match(h.ui.lede.textContent, /正常村/);
        assert.match(h.state.poiMarkers.get(target.id).tooltip(), /网格数据缺失/);
        h.selectPoi(target.id, {pan: false});
        assert.equal(h.state.selected, -1);
        assert.equal(h.ui.score.textContent, '—');
        assert.equal(h.ui.dailyChip.textContent, unknown);
        assert.match(h.ui.poiDetails.textContent, /异常村.*仅供县级天气参考/);
        h.window.print();
        assert.doesNotMatch(h.ui.priorityList.textContent + h.ui.printSheet.textContent, /异常村|旧榜热点理由/);
    }
});

test('只有旧榜单时仍按原顺序使用省略网格标识的村、真实零分和缺分的已绑定村', async () => {
    const fixture = twoCellGrid(['A', 'B'], ['A', 'B']);
    fixture.scores.cells.score[1] = 0;
    const h = await page('', fixture);
    const data = payload({day: {level: 2}});
    const compact = data.villages[0];
    const zero = {...compact, id: 'zero', cell_id: 'B', static_level: 1, static_score: 0};
    delete data.villages;
    data.priority[0].villages = [
        {...zero, id: 'bad', cell_id: null, reasons: ['旧榜理由']}, compact, zero,
        {...zero, id: 'unknown-score', static_score: null},
    ];
    h.applyDaily(data);
    assert.deepEqual(Array.from(h.priorityForDay(), v => [v.id, v.static_score]),
        [[compact.id, 65], ['zero', 0], ['unknown-score', null]]);
    assert.doesNotMatch(h.ui.priorityList.textContent, /旧榜理由/);
});

test('目录和榜单可以互补，同格的简短引用不必重复等级与分数', async () => {
    const h = await page('', twoCellGrid(['A', 'B'], ['A', 'B']));
    for (const gradeInCatalog of [true, false]) {
        const data = payload({day: {level: 2}});
        const {id, name, lon_wgs84, lat_wgs84} = data.villages[0];
        const ref = {id, cell_id: 'A'};
        const grade = {static_level: 3, static_score: 70};
        data.villages = [{...ref, name, lon_wgs84, lat_wgs84, ...(gradeInCatalog ? grade : {})}];
        data.priority[0].villages = [{...ref, ...(gradeInCatalog ? {} : grade)}];
        h.applyDaily(data);
        assert.deepEqual(Array.from(h.priorityForDay(), v => [v.id, v.daily_level, v.static_score]), [[id, 3, 70]]);
    }
});

test('跨日仅回新榜可用原始目录恢复村点，断网和空榜期间保留降级', async () => {
    const h = await page('', twoCellGrid(['A', 'B'], ['A', 'B']));
    const first = payload({day: {level: 2}});
    const village = {...first.villages[0], cell_id: 'A', static_score: 70};
    first.villages = [village];
    first.priority[0].villages = [{...village, static_score: 71}];
    h.requests[0].resolve({ok: true, json: async () => first});
    await flush();
    assert.equal(h.state.daily.villages[0].static_level, null);

    for (const [day, status] of [[28, 'offline'], [29, 'empty'], [30, 'ok']]) {
        h.advance('2026-09-' + day + 'T04:00:00Z');
        h.window.focus();
        const request = h.requests[h.requests.length - 1];
        if (status === 'offline') request.reject(new Error('offline'));
        else {
            const next = payload({day: {date: '2026-09-' + day, level: 2}});
            delete next.villages;
            next.priority[0].villages = status === 'empty' ? [] : [village];
            request.resolve({ok: true, json: async () => next});
        }
        await flush();
        assert.equal(h.state.daily.villages[0].static_level, status === 'ok' ? 3 : null);
        assert.equal(h.priorityForDay().length, status === 'ok' ? 1 : 0);
    }
    assert.equal(h.priorityForDay()[0].daily_level, 3);
    h.selectPoi(village.id, {pan: false});
    assert.equal(h.ui.score.textContent, '70');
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
    data.villages[0] = {...data.villages[0], cell_id: otherCell.id, static_level: otherCell.level, static_score: otherCell.score};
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
    assert.match(h.ui.poiDetails.textContent, /已发布的避暑地点/);
    assert.match(h.ui.poiDetails.textContent, /来源记录时段：08:00–18:00；当前开放情况待核实/);
    h.advance('2026-09-27T16:05:00Z');
    h.window.focus();
    assert.equal(h.state.poiById.get('cooling:verified').kind, 'candidates');
    const label = h.ui.searchOptions.children.find((item) => item.dataset.poiId === 'cooling:verified').value;
    assert.match(label, /候选避暑地点/);
    assert.doesNotMatch(label, /已发布/);
    h.applyDaily(null);
    assert.equal(h.state.poiById.get('cooling:verified').kind, 'candidates');
    assert.match(h.ui.poiDetails.textContent, /核验已过期，已降为候选/);
    assert.match(h.ui.poiCounts.textContent, /0已发布的避暑地点 · 暂未收录/);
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
    assert.match(text, /尚不能作为已开放的避暑地点/);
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
    assert.doesNotMatch(text, /尚不能作为已开放的避暑地点/);
    assert.equal(h.state.poiById.get('candidate:one').kind, 'candidates');
    assert.equal(h.state.layers.cooling.items.length, 0);
    assert.match(h.state.poiMarkers.get('candidate:one').tooltip(), /地点已核验/);
    h.selectPoi('candidate:old', {pan: false});
    assert.match(h.ui.poiDetails.textContent, /尚不能作为已开放的避暑地点/);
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
    assert.match(h.ui.poiCounts.textContent, /0已发布的避暑地点/);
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

test('原生打印在加载前和跨日后不带出上次名单，按钮与原生内容一致', async () => {
    const h = await page();
    h.window.print();
    assert.match(h.ui.printSheet.textContent, /风险暂不可判定/);
    h.applyDaily(payload());
    h.ui.print.listeners.click();
    const buttonText = h.ui.printSheet.textContent;
    assert.match(buttonText, /测试村.*行动卡/);
    h.ui.printSheet.textContent = '';
    h.window.print();
    assert.equal(h.ui.printSheet.textContent, buttonText);
    h.advance('2026-09-27T16:01:00Z');
    h.window.print();
    assert.match(h.ui.printSheet.textContent, /风险暂不可判定/);
    assert.doesNotMatch(h.ui.printSheet.textContent, /测试村|常规随访|热危险 0 级/);
});

test('首包跨午夜到达时重新请求当日预报，同一天不会重复请求', async () => {
    const h = await page();
    h.advance('2026-09-27T16:01:00Z');
    h.requests[0].resolve({ok: true, json: async () => payload()});
    await flush();
    assert.equal(h.requests.length, 2);
    assert.equal(h.currentHazard(), null);
    h.window.focus();
    assert.equal(h.requests.length, 2);
    h.requests[1].resolve({ok: true, json: async () => payload({day: {date: '2026-09-28', level: 2}})});
    await flush();
    assert.equal(h.currentHazard(), 2);
});

test('跨日刷新乱序返回时，较早的失败响应不能覆盖新预报', async () => {
    const h = await page();
    h.requests[0].resolve({ok: true, json: async () => payload()});
    await flush();
    h.advance('2026-09-27T16:01:00Z');
    h.window.focus();
    h.advance('2026-09-28T16:01:00Z');
    h.window.focus();
    h.requests[2].resolve({ok: true, json: async () => payload({day: {date: '2026-09-29', level: 3}})});
    await flush();
    h.requests[1].reject(new Error('offline'));
    await flush();
    assert.equal(h.currentHazard(), 3);
    assert.equal(h.requests.length, 3);
    h.window.print();
    assert.match(h.ui.printSheet.textContent, /热危险 3 级.*测试村/);
});

test('预选次日后跨午夜，旧批次在新请求前和等待期间都不能参与判断', async () => {
    const h = await page();
    const data = payload();
    const next = payload({day: {date: '2026-09-28', level: 3}});
    data.days.push(next.days[0]);
    data.priority.push(next.priority[0]);
    h.applyDaily(data);
    h.setDay(1);
    assert.equal(h.currentHazard(), 3);
    h.advance('2026-09-27T16:00:00Z');
    h.window.print();
    assert.doesNotMatch(h.ui.printSheet.textContent, /测试村|热危险 3 级|和风天气/);
    assert.doesNotMatch(h.ui.days.textContent, /今天|30°|22°/);
    assert.match(h.ui.forecastSource.textContent, /正在读取天气预报/);
    h.window.focus();
    assertUnknown(h);
    h.requests[1].resolve({ok: true, json: async () => next});
    await flush();
    assert.equal(h.currentHazard(), 3);
});

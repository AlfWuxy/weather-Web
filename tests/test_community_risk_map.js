const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const template = fs.readFileSync(path.join(root, 'templates/community_risk.html'), 'utf8');
const rows = [
    { community: '甲村', risk_index: 82 },
    { community: '乙<&村', risk_index: 73, svi_percentile: 85, longitude: 116.1, latitude: 29.1 },
    { community: '丙村', risk_index: 42, longitude: 116.2, latitude: 29.2 }
];

class Element {
    constructor() {
        this.children = [];
        this.style = {};
        this.attributes = {};
        this.events = new Map();
        this.classList = { add() {}, remove() {} };
    }
    get firstChild() { return this.children[0]; }
    get textContent() { return (this._text || '') + this.children.map(child => child.textContent).join(''); }
    set textContent(value) { this.children = []; this._text = String(value); }
    replaceChildren(...children) { this._text = ''; this.children = children; }
    getContext() { return this; }
    appendChild(child) { this.children.push(child); }
    removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
    setAttribute(key, value) { this.attributes[key] = value; }
    addEventListener(key, handler) { this.events.set(key, handler); }
    fire(key) { this.events.get(key)?.call(this, { preventDefault() {} }); }
}

function page(sdkState = 'ready', withCharts = false) {
    const nodes = new Map();
    function element(id) {
        if (!nodes.has(id)) nodes.set(id, new Element());
        return nodes.get(id);
    }
    element('layerSelect').value = 'risk_index';
    const layers = new Set();
    const centers = [];
    const opened = [];
    const requests = [];
    const charts = new Set();
    let complete;
    class MapView {
        constructor() { if (sdkState === 'broken') throw new Error('地图实例未能创建'); }
        add(shapes) { shapes.forEach(shape => layers.add(shape)); }
        remove(shape) { layers.delete(shape); }
        destroy() { layers.clear(); if (sdkState === 'draw-failure') throw new Error('地图清理失败'); }
        addControl() {}
        setFitView() {}
        setZoomAndCenter(zoom, coords) { centers.push([zoom, ...coords]); }
        on(name, callback) { if (name === 'complete') complete = callback; }
    }
    class Shape {
        constructor(options) {
            if (sdkState === 'draw-failure' && options.position?.[0] === 116.2) throw new Error('标记构造失败');
            this.options = options;
            this.events = new Map();
        }
        on(event, callback) { this.events.set(event, callback); }
        off(event, callback) { if (this.events.get(event) === callback) this.events.delete(event); }
        click() { this.events.get('click')?.(); }
    }
    class InfoWindow {
        constructor(options) { this.html = options.content; }
        open(map, coords) { this.coords = [...coords]; this.closed = false; opened.push(this); }
        close() { this.closed = true; }
    }
    const sandbox = {
        document: {
            createElement: () => new Element(),
            getElementById(id) { return id === 'community-map-sdk' && sdkState === 'missing' ? null : element(id); },
            querySelectorAll() { return [...nodes].filter(([id]) => id.startsWith('kpi')).map(([, node]) => node); }
        },
        console: { warn() {} },
        fetch(url) {
            assert.equal(url, '/api/community/risk-map-v2');
            return new Promise(resolve => requests.push(resolve));
        }
    };
    sandbox.window = sandbox;
    const sdk = {
        Map: MapView, Circle: Shape, Marker: Shape, InfoWindow, Pixel: class {},
        Scale: class {}, ToolBar: class {}, plugin(plugins, callback) { callback(); }
    };
    if (sdkState === 'placeholder') sandbox.AMap = {};
    else if (sdkState !== 'missing' && sdkState !== 'downloading') sandbox.AMap = sdk;
    if (withCharts) sandbox.Chart = class {
        constructor() { charts.add(this); }
        destroy() { charts.delete(this); }
    };
    const context = vm.createContext(sandbox);
    const extraJs = template.split('{% block extra_js %}')[1];
    for (const [, attrs, body] of extraJs.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)) {
        if (attrs.includes('src=')) {
            const local = attrs.match(/url_for\('static', filename='([^']+)'\)/);
            if (local) vm.runInContext(fs.readFileSync(path.join(root, 'static', local[1]), 'utf8'), context);
        } else {
            const script = body.replace('{{ communities|tojson|safe }}', '[]')
                .replace('{{ community_coords|tojson|safe }}', '{}')
                .replace('{{ amap_security_js_code|tojson }}', '""');
            vm.runInContext(script, context);
        }
    }
    if (sdkState === 'ready' || sdkState === 'draw-failure') complete();
    async function reply(data, index = 0) {
        const [resolve] = requests.splice(index, 1);
        assert.ok(resolve, '应当有一次社区风险请求待返回');
        resolve({ ok: !data.error, json: async () => data });
        await new Promise(finish => setImmediate(finish));
    }
    function sdkLoaded() {
        sandbox.AMap = sdk;
        element('community-map-sdk').fire('load');
    }
    return { element, layers, centers, opened, requests, charts, reply, sdkLoaded, mapReady: () => complete() };
}

test('半径区分真实零风险与缺测时的默认绘制大小', async () => {
    const view = page();
    await view.reply({ success: true, rankings: [
        { ...rows[1], risk_index: 0 },
        { ...rows[2], risk_index: null }
    ] });
    const radii = [...view.layers].filter(layer => layer.options.center).map(layer => layer.options.radius);
    assert.deepEqual(radii, [360, 360 + 55 * 7]);
});

for (const listId of ['community-list', 'detailTableBody']) {
    test(listId + ' 按社区定位，缺坐标的第一行不能打开第二行', async () => {
        const view = page();
        await view.reply({ success: true, rankings: rows });
        const [a, b, c] = view.element(listId).children;
        a.fire('click');
        assert.equal(view.centers.length, 0);
        assert.equal(view.opened.length, 0);
        b.fire('click');
        assert.deepEqual(view.centers.at(-1), [14, 116.1, 29.1]);
        assert.match(view.opened.at(-1).html, /乙&lt;&amp;村/);
        assert.doesNotMatch(view.opened.at(-1).html, /乙<&村/);
        c.fire('click');
        assert.deepEqual(view.centers.at(-1), [14, 116.2, 29.2]);
        assert.match(view.opened.at(-1).html, /丙村/);
        assert.deepEqual(view.opened.at(-1).coords, [116.2, 29.2]);
    });
}

test('切换图层清除旧覆盖物与弹窗，原有明细能定位到新图层', async () => {
    const view = page();
    await view.reply({ success: true, rankings: rows });
    const shapes = [...view.layers];
    assert.equal(shapes.length, 4);
    const oldMarker = shapes.find(shape => shape.options.content);
    assert.match(oldMarker.options.content, /乙&lt;&amp;村/);
    oldMarker.click();
    const oldPopup = view.opened.at(-1);
    const layer = view.element('layerSelect');
    layer.value = 'vulnerability';
    layer.fire('change');
    assert.equal(view.requests.length, 0);
    assert.equal(view.layers.size, 4);
    assert.ok(shapes.every(shape => !view.layers.has(shape)));
    assert.equal(oldPopup.closed, true);
    oldMarker.click();
    assert.equal(view.opened.length, 1);
    view.element('detailTableBody').children[1].fire('click');
    assert.match(view.opened.at(-1).html, /脆弱性极高/);
    assert.notEqual(view.opened.at(-1), oldPopup);
});

for (const result of [{ success: true, rankings: [] }, { error: 'weather_unavailable' }]) {
    test((result.error || '空结果') + ' 撤下旧地图、弹窗和两种定位入口', async () => {
        const view = page();
        await view.reply({ success: true, rankings: rows });
        const oldDetail = view.element('detailTableBody').children[1];
        oldDetail.fire('click');
        const oldPopup = view.opened.at(-1);
        view.element('riskFilterForm').fire('submit');
        await view.reply(result);
        assert.equal(view.layers.size, 0);
        assert.equal(oldPopup.closed, true);
        assert.ok(!view.element('detailTableBody').children.includes(oldDetail));
        assert.equal(view.element('community-list').children[0].type, undefined);
        view.element('layerSelect').fire('change');
        oldDetail.fire('click');
        assert.equal(view.layers.size, 0);
        assert.equal(view.opened.length, 1);
    });
}

test('天气已撤回后，较早请求的迟到成功不能再激活旧排名', async () => {
    const view = page();
    view.element('riskFilterForm').fire('submit');
    await view.reply({ error: 'weather_unavailable' }, 1);
    await view.reply({ success: true, rankings: rows });
    assert.equal(view.layers.size, 0);
    assert.equal(view.element('community-list').children[0].type, undefined);
    assert.equal(view.element('detailTableBody').children.length, 1);
});

test('请求期间切换图层按当前选择显示，普通请求错误保留已展示的地图和明细', async () => {
    const view = page();
    const layer = view.element('layerSelect');
    layer.value = 'vulnerability';
    layer.fire('change');
    assert.equal(view.requests.length, 1);
    await view.reply({ success: true, rankings: rows });
    const detail = view.element('detailTableBody').children[1];
    detail.fire('click');
    const popup = view.opened.at(-1);
    assert.match(popup.html, /脆弱性极高/);
    view.element('riskFilterForm').fire('submit');
    await view.reply({ error: 'temporary_failure' });
    assert.equal(view.layers.size, 4);
    assert.equal(popup.closed, false);
    assert.equal(view.element('detailTableBody').children[1], detail);
});

test('无地图组件时仍可查看三行排名及明细', async () => {
    const view = page('missing');
    await view.reply({ success: true, rankings: rows });
    assert.match(view.element('map').innerHTML, /地图密钥未配置/);
    assert.equal(view.element('detailTableBody').children.length, 3);
    const ranking = view.element('community-list').children;
    assert.equal(ranking.length, 3);
    assert.equal(ranking[0].attributes['aria-label'], '定位到甲村并查看风险详情');
    ranking[1].fire('click');
    assert.equal(view.opened.length, 0);
});

for (const state of ['pending', 'downloading', 'placeholder', 'broken']) {
    test('AMap ' + state + ' 时首屏仅请求一次，非地图库可正常使用', async () => {
        const view = page(state);
        assert.equal(view.requests.length, 1);
        await view.reply({ success: true, rankings: rows, summary: { total_communities: 3 } });
        assert.equal(view.element('community-list').children.length, 3);
        assert.equal(view.element('kpiCommunities').textContent, '3');
        const detail = view.element('detailTableBody').children[1];
        detail.fire('click');
        assert.equal(view.layers.size, 0);
        assert.equal(view.opened.length, 0);
        if (state === 'broken') {
            assert.match(view.element('map').innerHTML, /地图暂不可用/);
            return;
        }
        if (state !== 'pending') view.sdkLoaded();
        view.mapReady();
        const shapes = [...view.layers];
        assert.equal(shapes.length, 4);
        view.mapReady();
        assert.deepEqual([...view.layers], shapes);
        assert.equal(view.requests.length, 0);
        detail.fire('click');
        assert.match(view.opened.at(-1).html, /乙&lt;&amp;村/);
    });
}

test('天气撤回时清除统计、矩阵、优先行动、图表及本次计算说明；恢复后可显示真实零值', async () => {
    const view = page('ready', true);
    await view.reply({
        success: true, rankings: rows,
        summary: { total_communities: 3, heatrisk_counts: {'4': 1}, equity_priority_count: 2,
            hotspot_counts: {'热点(95%)': 2}, data_coverage_ratio: 0.7, median_uncertainty_index: 25, total_expected_excess: 4 },
        impact_likelihood_matrix: { counts: {low: {low: 2}} },
        equity_stratification: { quartiles: [{stratum: 'Q4'}], priority_communities: [{community: '上轮社区'}] },
        methodology: ['上轮的天气资料'], management_suggestions: [{category: '上轮分类', advice: '上轮行动建议'}]
    });
    assert.equal(view.element('kpiCommunities').textContent, '3');
    assert.equal(view.element('kpiHighRisk').textContent, '1');
    assert.equal(view.charts.size, 2);
    const oldAdvice = view.element('managementSuggestions').firstChild;
    const oldPriority = view.element('equityPriorityList').firstChild;
    view.element('riskFilterForm').fire('submit');
    await view.reply({ error: 'weather_unavailable' });
    for (const id of ['Communities', 'HighRisk', 'EquityPriority', 'Hotspot', 'Coverage', 'Uncertainty', 'Excess']) {
        assert.equal(view.element('kpi' + id).textContent, '--');
    }
    assert.equal(view.element('analysisMeta').textContent, '天气更新中');
    assert.equal(view.charts.size, 0);
    assert.ok(!view.element('managementSuggestions').children.includes(oldAdvice));
    assert.ok(!view.element('equityPriorityList').children.includes(oldPriority));
    for (const id of ['impactLikelihoodBody', 'equityQuartileBody', 'managementSuggestions', 'equityPriorityList', 'methodologyList']) {
        assert.match(view.element(id).textContent, /天气更新中/);
    }
    view.element('riskFilterForm').fire('submit');
    await view.reply({ success: true, rankings: [], summary: { total_communities: 0, heatrisk_counts: {} } });
    assert.equal(view.element('kpiCommunities').textContent, '0');
    assert.equal(view.element('kpiHighRisk').textContent, '0');
});

test('绘制中断仍显示本次排名和指标', async () => {
    const view = page('draw-failure');
    await view.reply({ success: true, rankings: rows, summary: {total_communities: 3} });
    assert.equal(view.layers.size, 0);
    assert.equal(view.element('community-list').children.length, 3);
    assert.equal(view.element('kpiCommunities').textContent, '3');
});

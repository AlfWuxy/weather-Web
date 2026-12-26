const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const template = fs.readFileSync(path.join(root, 'templates/community_risk.html'), 'utf8');
// 与社区风险页服务端注入的 JSON 字段一致；行排名不会携带整份分档定义。
const gradeMetadata = [
    ['最小', '#16a34a', '0 ≤ 指数 < 20'], ['轻微', '#84cc16', '20 ≤ 指数 < 40'],
    ['中等', '#f59e0b', '40 ≤ 指数 < 60'], ['高', '#dc2626', '60 ≤ 指数 < 80'],
    ['极高', '#7f1d1d', '80 ≤ 指数 ≤ 100']
].map(([name, color, range], level) => ({
    level, name, color, description: `${range}：项目综合风险等级 ${level}（${name}）`
}));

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
        const classes = new Set();
        this.classList = {
            add: name => classes.add(name), remove: name => classes.delete(name), contains: name => classes.has(name)
        };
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

function page(sdkState = 'ready', withCharts = false, grades = gradeMetadata) {
    const nodes = new Map();
    function element(id) {
        if (!nodes.has(id)) nodes.set(id, new Element());
        return nodes.get(id);
    }
    element('layerSelect').value = 'risk_index';
    element('weatherUnavailableAlert').classList.add('d-none');
    const warnings = [];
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
        console: { warn(...parts) { warnings.push(parts.map(String).join(' ')); } },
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
        constructor(_canvas, config) { this.config = config; charts.add(this); }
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
                .replace('{{ community_risk_levels|tojson }}', JSON.stringify(grades))
                .replace('{{ amap_security_js_code|tojson }}', '""');
            vm.runInContext(script, context);
        }
    }
    if (sdkState === 'ready' || sdkState === 'draw-failure') complete();
    async function reply(data, index = 0, ok = !data.error) {
        const [resolve] = requests.splice(index, 1);
        assert.ok(resolve, '应当有一次社区风险请求待返回');
        resolve({ ok, json: async () => data });
        await new Promise(finish => setImmediate(finish));
    }
    function sdkLoaded() {
        sandbox.AMap = sdk;
        element('community-map-sdk').fire('load');
    }
    return { element, layers, centers, opened, requests, charts, warnings, reply, sdkLoaded, mapReady: () => complete() };
}

function layerBadges(view) {
    return view.element('community-list').children.map(item => item.firstChild.children[1]);
}

function layerLegend(view) {
    return view.element('layerLegend').children.map(item => ({
        label: item.children[1].textContent, color: item.firstChild.style.backgroundColor
    }));
}

test('舍入后同为 60.0 的两个社区保留服务端不同的等级、颜色和分布', async () => {
    const view = page('ready', true);
    // 服务端以未舍入的 59.96 和 60.0 分档；API 的 risk_index 都保留一位小数。
    const ranked = [
        { ...rows[1], risk_index: 60, heatrisk_level: 2, heatrisk_label: '中等', heatrisk_color: '#f59e0b' },
        { ...rows[2], risk_index: 60, heatrisk_level: 3, heatrisk_label: '高', heatrisk_color: '#dc2626' }
    ];
    await view.reply({ success: true, rankings: ranked, summary: { heatrisk_counts: {0: 0, 1: 0, 2: 1, 3: 1, 4: 0} } });
    const badges = layerBadges(view);
    const circles = [...view.layers].filter(shape => shape.options.center);
    const markers = [...view.layers].filter(shape => shape.options.content);
    const legend = layerLegend(view);
    const bar = [...view.charts].find(chart => chart.config.type === 'bar').config.data;
    assert.deepEqual([...bar.labels], ['0', '1', '2', '3', '4']);
    assert.deepEqual([...bar.datasets[0].data], [0, 0, 1, 1, 0]);
    ranked.forEach((row, i) => {
        const grade = new RegExp('等级 ' + row.heatrisk_level);
        assert.match(badges[i].textContent, grade);
        assert.equal(badges[i].style.backgroundColor, row.heatrisk_color);
        assert.equal(circles[i].options.fillColor, row.heatrisk_color);
        assert.ok(markers[i].options.content.includes(row.heatrisk_color));
        assert.match(markers[i].options.content, /60\.0/);
        markers[i].click();
        assert.match(view.opened.at(-1).html, grade);
        assert.ok(view.opened.at(-1).html.includes(row.heatrisk_label));
        assert.equal(legend[row.heatrisk_level].color, row.heatrisk_color);
        assert.match(legend[row.heatrisk_level].label, grade);
        assert.equal(bar.datasets[0].backgroundColor[row.heatrisk_level], row.heatrisk_color);
        const detail = view.element('detailTableBody').children[i].children;
        assert.match(detail[2].textContent, new RegExp(row.heatrisk_level + '.*' + row.heatrisk_label));
        assert.equal(detail[3].textContent, '60.0');
    });
});

test('无效等级不按分数补档，合法零值可用，缺测坐标轴不生成散点', async () => {
    const view = page('ready', true);
    const invalidLevels = [undefined, null, '', '   ', '0x2', false, [], {}, -1, 1.5, 5];
    const ranked = [
        { ...rows[1], risk_index: 0, svi_percentile: 0, heatrisk_level: 0, heatrisk_label: '最小', heatrisk_color: '#16a34a' },
        ...invalidLevels.map((value, i) => ({ community: '待定' + i, risk_index: 80, heatrisk_level: value,
            heatrisk_label: '极高', heatrisk_color: '#7f1d1d' })),
        { ...rows[2], risk_index: null, svi_percentile: 50, heatrisk_level: 2, heatrisk_label: '中等', heatrisk_color: '#f59e0b' }
    ];
    await view.reply({ success: true, rankings: ranked });
    const badges = layerBadges(view);
    assert.match(badges[0].textContent, /等级 0/);
    assert.equal(view.element('detailTableBody').children[0].children[3].textContent, '0.0');
    for (let i = 1; i <= invalidLevels.length; i++) {
        assert.match(badges[i].textContent, /数据不足/);
        assert.equal(badges[i].style.backgroundColor, '#94a3b8');
        assert.doesNotMatch(view.element('detailTableBody').children[i].children[2].textContent, /极高|等级 [0-4]/);
    }
    assert.match(badges.at(-1).textContent, /等级 2/);
    assert.equal(view.element('detailTableBody').children.at(-1).children[3].textContent, '--');
    const scatter = [...view.charts].find(chart => chart.config.type === 'bubble').config.data.datasets[0].data;
    assert.deepEqual(Array.from(scatter, dot => [dot.x, dot.y]), [[0, 0]]);
});

test('标记、列表、图例和柱图共用服务端分档元数据，异常行颜色不进入样式', async () => {
    const custom = gradeMetadata.map(grade => grade.level === 2 ? { ...grade, color: '#bc9012' } : grade);
    const view = page('ready', true, custom);
    const ranked = [
        { ...rows[1], heatrisk_level: 2, heatrisk_label: '中等', heatrisk_color: '#f59e0b' },
        { ...rows[2], heatrisk_level: 1, heatrisk_label: '轻微', heatrisk_color: 'invalid-color-value' }
    ];
    await view.reply({ success: true, rankings: ranked });
    const badges = layerBadges(view), legend = layerLegend(view);
    const bar = [...view.charts].find(chart => chart.config.type === 'bar').config.data.datasets[0];
    const markers = [...view.layers].filter(shape => shape.options.content);
    ranked.forEach((row, i) => {
        const color = badges[i].style.backgroundColor;
        assert.match(color, /^#[\da-f]{6}$/i);
        assert.equal(legend[row.heatrisk_level].color, color);
        assert.equal(bar.backgroundColor[row.heatrisk_level], color);
        assert.ok(markers[i].options.content.includes(color));
        assert.doesNotMatch(markers[i].options.content, /invalid-color-value/);
    });
    assert.equal(badges[0].style.backgroundColor, '#bc9012');
});

test('初次加载、空结果与撤回后的图例都保留完整五档连续区间和名称', async () => {
    const view = page();
    function checkLegend() {
        assert.equal(view.element('heatLevelLegendNote').hidden, false);
        assert.deepEqual(layerLegend(view).slice(0, 5), gradeMetadata.map(grade => ({
            label: grade.description, color: grade.color
        })));
    }
    checkLegend();
    await view.reply({ success: true, rankings: [], summary: { total_communities: 0 } });
    checkLegend();
    view.element('riskFilterForm').fire('submit');
    await view.reply({ error: 'weather_unavailable' });
    checkLegend();
});

test('脆弱性和不确定性的标记保留临界值小数，真实零值不补小数', async () => {
    const view = page();
    await view.reply({ success: true, rankings: [
        { ...rows[1], svi_percentile: 59.9, uncertainty_index: 74.9 },
        { ...rows[2], svi_percentile: 0, uncertainty_index: 0 }
    ] });
    for (const [layer, text, levelLabel, zero] of [
        ['vulnerability', '>59.9%<', '脆弱性中等', '>0%<'],
        ['uncertainty', '>74.9<', '不确定性较高', '>0<']
    ]) {
        const select = view.element('layerSelect');
        select.value = layer;
        select.fire('change');
        assert.equal(layerBadges(view)[0].textContent, levelLabel);
        const markers = [...view.layers].filter(shape => shape.options.content);
        assert.ok(markers[0].options.content.includes(text), markers[0].options.content);
        assert.ok(markers[1].options.content.includes(zero));
    }
});

test('切换三个专题图层分别沿用各自的分档、图例顺序和空值含义', async () => {
    const view = page();
    const ranked = [
        { ...rows[1], svi_percentile: 60, uncertainty_index: 75, hotspot_category: '冷点(95%)', hotspot_z: -2.1 },
        { ...rows[2], svi_percentile: 0, uncertainty_index: 0, hotspot_category: '无显著', hotspot_z: 0 },
        { community: '缺测', svi_percentile: ' ', uncertainty_index: false, hotspot_category: '样本不足' }
    ];
    await view.reply({ success: true, rankings: ranked });
    for (const [layer, labels, colors, legendOrder] of [
        ['vulnerability', ['脆弱性较高', '脆弱性较低', '数据不足'], ['#2563eb', '#22c55e', '#94a3b8'],
            ['#1e3a8a', '#2563eb', '#0ea5e9', '#22c55e']],
        ['uncertainty', ['不确定性很高', '不确定性较低', '数据不足'], ['#b91c1c', '#22c55e', '#94a3b8'],
            ['#b91c1c', '#ea580c', '#f59e0b', '#22c55e']],
        ['hotspot', ['冷点(95%)', '无显著', '样本不足'], ['#3b82f6', '#64748b', '#64748b'],
            ['#b91c1c', '#ef4444', '#3b82f6', '#1d4ed8', '#64748b']]
    ]) {
        const select = view.element('layerSelect');
        select.value = layer;
        select.fire('change');
        const badges = layerBadges(view);
        assert.equal(view.element('heatLevelLegendNote').hidden, true);
        if (layer === 'hotspot') {
            [...view.layers].find(shape => shape.options.content).click();
            const html = view.opened.at(-1).html;
            assert.equal(html.split('冷点(95%)').length - 1, 1, '同一热点状态应只说明一次');
        }
        assert.deepEqual(badges.map(badge => badge.textContent), labels);
        assert.deepEqual(badges.map(badge => badge.style.backgroundColor), colors);
        assert.deepEqual(layerLegend(view).slice(0, legendOrder.length).map(item => item.color), legendOrder);
    }
});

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

function noCommunityResult(cacheHit) {
    return {
        success: true, cache_hit: cacheHit, rankings: [],
        summary: { data_available: false, data_status: 'community_table_empty', data_message: '内部诊断样本',
            total_communities: 0, total_expected_excess: 0, historical_component_available: false },
        impact_likelihood_matrix: { impact_levels: ['low', 'medium', 'high', 'very_high'],
            likelihood_levels: ['low', 'medium', 'high', 'very_high'], counts: {} },
        methodology: ['内部诊断样本'], management_suggestions: []
    };
}

for (const cacheHit of [false, true]) {
    test((cacheHit ? '缓存' : '新计算') + '的成功响应明确无社区数据时撤回旧分析，下一份有效零值正常显示', async () => {
        const view = page('ready', true);
        await view.reply({
            success: true, rankings: rows, summary: { total_communities: 3, heatrisk_counts: {'4': 1},
                data_coverage_ratio: 0.7, equity_priority_count: 2, hotspot_counts: {'热点(95%)': 2},
                median_uncertainty_index: 12, total_expected_excess: 4 },
            equity_stratification: { quartiles: [{stratum: 'Q4'}], priority_communities: [{community: '前次社区'}] },
            methodology: ['前次计算说明'], management_suggestions: [{category: '前次分类', advice: '前次行动建议'}]
        });
        const oldDetail = view.element('detailTableBody').children[1];
        const oldRanking = view.element('community-list').children[1];
        const legend = layerLegend(view);
        assert.equal(view.layers.size, 4);
        assert.equal(view.charts.size, 2);
        oldRanking.fire('click');
        const popup = view.opened.at(-1);
        const oldContent = ['impactLikelihoodBody', 'equityQuartileBody', 'equityPriorityList', 'managementSuggestions', 'methodologyList']
            .map(id => [id, view.element(id).firstChild]);

        const result = noCommunityResult(cacheHit);
        if (cacheHit) {
            // 即使旧缓存附带了多余的行和诊断文案，也应按明确的不可用标记处理。
            result.rankings = [{ ...rows[1], community: '内部档案样本' }];
            result.management_suggestions = [{category: '内部诊断样本', advice: '内部诊断样本'}];
        }
        view.element('riskFilterForm').fire('submit');
        await view.reply(result);
        assert.equal(view.element('analysisMeta').textContent, '社区数据暂不可用');
        const alert = view.element('weatherUnavailableAlert');
        assert.equal(alert.classList.contains('d-none'), false);
        assert.match(alert.textContent, /社区数据/);
        assert.doesNotMatch(alert.textContent, /天气|内部/);
        assert.deepEqual(layerLegend(view), legend);
        assert.equal(view.layers.size, 0);
        assert.equal(popup.closed, true);
        assert.equal(view.charts.size, 0);
        for (const id of ['Communities', 'HighRisk', 'EquityPriority', 'Hotspot', 'Coverage', 'Uncertainty', 'Excess']) {
            assert.equal(view.element('kpi' + id).textContent, '--');
        }
        for (const [id, oldNode] of [...oldContent, ['detailTableBody', oldDetail], ['community-list', oldRanking]]) {
            const node = view.element(id);
            assert.ok(!node.children.includes(oldNode));
            assert.match(node.textContent, /社区数据/);
            assert.doesNotMatch(node.textContent, /前次|内部/);
        }
        view.element('layerSelect').fire('change');
        oldDetail.fire('click');
        oldRanking.fire('click');
        assert.equal(view.opened.length, 1);
        assert.equal(view.layers.size, 0);

        view.element('riskFilterForm').fire('submit');
        await view.reply({
            success: true, rankings: [{ ...rows[1], risk_index: 0, heatrisk_level: 0, svi_percentile: 0 }],
            summary: { data_available: true, total_communities: 1, heatrisk_counts: {'0': 1},
                total_expected_excess: 0, data_coverage_ratio: 0 }
        });
        assert.equal(alert.classList.contains('d-none'), true);
        assert.equal(view.element('kpiHighRisk').textContent, '0');
        assert.equal(view.element('kpiExcess').textContent, '0.0');
        assert.equal(view.element('kpiCoverage').textContent, '0.0%');
        assert.equal(view.element('detailTableBody').firstChild.children[3].textContent, '0.0');
        assert.equal(view.layers.size, 2);
        assert.equal(view.charts.size, 2);
    });
}

test('迟到的成功或无社区数据缓存不能改变最新结果', async () => {
    const view = page('ready', true);
    const form = view.element('riskFilterForm');
    form.fire('submit');
    await view.reply(noCommunityResult(false), 1);
    await view.reply({ success: true, cache_hit: true, rankings: rows });
    assert.equal(view.element('analysisMeta').textContent, '社区数据暂不可用');
    assert.equal(view.charts.size, 0);
    assert.equal(view.layers.size, 0);

    form.fire('submit');
    form.fire('submit');
    await view.reply({ success: true, rankings: rows, summary: { total_communities: 3 } }, 1);
    await view.reply(noCommunityResult(true));
    assert.equal(view.element('kpiCommunities').textContent, '3');
    assert.equal(view.layers.size, 4);
    assert.equal(view.charts.size, 2);
    assert.equal(view.element('weatherUnavailableAlert').classList.contains('d-none'), true);
});

test('HTTP 错误正文不能发布新排名，接口诊断不回显到页面或控制台', async () => {
    const view = page('ready', true);
    await view.reply({ success: true, rankings: rows, summary: { total_communities: 3 } });
    const oldDetail = view.element('detailTableBody').children[1];
    for (const response of [
        { success: true, rankings: [{ ...rows[1], community: '内部档案样本' }], message: '内部诊断样本' },
        { success: false, message: '内部诊断样本' }
    ]) {
        view.element('riskFilterForm').fire('submit');
        await view.reply(response, 0, false);
        assert.equal(view.element('detailTableBody').children[1], oldDetail);
        assert.equal(view.layers.size, 4);
        assert.match(view.element('community-list').textContent, /暂时无法加载/);
        assert.doesNotMatch(view.element('community-list').textContent, /内部/);
        assert.doesNotMatch(view.warnings.join(' '), /内部/);
    }
});

test('绘制中断仍显示本次排名和指标', async () => {
    const view = page('draw-failure');
    await view.reply({ success: true, rankings: rows, summary: {total_communities: 3} });
    assert.equal(view.layers.size, 0);
    assert.equal(view.element('community-list').children.length, 3);
    assert.equal(view.element('kpiCommunities').textContent, '3');
});

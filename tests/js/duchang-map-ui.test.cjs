/* 用固定公开网格和最小界面替身验证地图控件，不需要服务器、底图服务或网络。 */
'use strict';
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const {runInNewContext} = require('node:vm');
const model = require('../../static/js/duchang-comparison.js');
const base = readFileSync(resolve(__dirname, '../../static/data/gis/duchang_heat_exposure_cells.geojson'));
const fusion = require('../../static/data/gis/duchang_spatial_fusion_evidence.json');
const routes = require('../../static/data/gis/duchang_route_evidence.json');
const {facilities} = require('../../static/data/gis/duchang_public_facilities.json');

function element() {
    return {
        dataset: {}, style: {}, classList: {toggle() {}}, events: {}, children: [],
        addEventListener(k, fn) {this.events[k] = fn;},
        setAttribute(k, v) {this[k] = v;}, removeAttribute(k) {delete this[k];},
        append(...items) {this.children.push(...items);},
        appendChild(item) {this.append(item);},
        replaceChildren(...items) {this.children = items;},
        querySelectorAll() {return [];}, querySelector: element, cloneNode: element,
        selectedOptions: [{textContent: '全部排除'}]
    };
}

// 只替代底层绘制。坐标变换、点选处理、图例和 URL 参数均运行站内代码。
function leaflet(markers) {
    return {
        svg() {}, DomEvent: {stopPropagation(e) {e.stopped = true;}},
        geoJSON() {
            return {addTo() {return this;}, remove() {}, clearLayers() {}, addData() {}, setStyle() {}};
        },
        circleMarker(position, options) {
            const el = element();
            const marker = {
                position, options, events: {}, getElement() {return el;},
                setLatLng(p) {this.position = p;}, on(k, fn) {this.events[k] = fn;},
                bindTooltip() {return this;}, bindPopup() {return this;}, openPopup() {}
            };
            markers.push(marker);
            return marker;
        },
        layerGroup(list) {
            return {remove() {}, addTo() {list.forEach(m => m.events.add());}};
        }
    };
}

async function start({failure, wrongCell = false, params = ''} = {}) {
    const elements = new Map();
    const el = id => {
        if (!elements.has(id)) elements.set(id, element());
        return elements.get(id);
    };
    const geometry = ['rectified', 'native'].map(mode => {
        const item = el(mode);
        item.dataset.geometryMode = mode;
        return item;
    });
    const document = {getElementById: el, createElement: element, createDocumentFragment: element, querySelector: el,
        querySelectorAll: selector => selector === '[data-geometry-mode]' ? geometry : []};
    const markers = [];
    const points = facilities.map(({cell_id, name, lat, lon}) => ({cell_id, name, lat, lon}));
    if (wrongCell) points[0].cell_id = points[1].cell_id;
    el('heatExposureGisApp').dataset.geojsonUrl = 'base';
    el('gisToggleFacilities').disabled = true;
    for (const key of ['gisFacilitiesControl', 'gisDownload', 'gisStatLine', 'gisBaseVerified', 'dcScenario']) {
        el(key).hidden = true;
    }
    const layer = {digits: 1, palette: Array(6).fill('#fff')};
    el('dcConfig').textContent = JSON.stringify({
        base: 'ok', fusion: {url: 'fusion'}, routes: {url: 'routes'}, markers: points,
        layers: {hvi_intensity_score: layer, risk_burden_score: layer}
    });
    const location = new URL('https://example.invalid/map?' + params);
    const window = {addEventListener() {}, location, DuchangComparison: {...model,
        async fetchVerified(ref, publish) {
            if (failure === ref.url) throw Error('checksum');
            if (ref.url === 'base') {
                const data = JSON.parse(base);
                if (failure === 'structure') data.features.pop();
                publish(base);
                return data;
            }
            return ref.url === 'fusion' ? fusion : routes;
        }
    }};
    const errors = [];
    const sandbox = {window, document, location, URL, URLSearchParams, Blob, console: {error: (...args) => errors.push(args)}};
    const run = filename => runInNewContext(readFileSync(resolve(__dirname, '../../static/js/', filename), 'utf8'), sandbox);
    run('duchang-map-ui.js');
    let state;
    const installMarkers = window.DuchangMapUI.markerToggle;
    window.DuchangMapUI.markerToggle = (s, ...rest) => {
        state = s;
        state.map = {createPane: () => ({style: {}})};
        window.L = leaflet(markers);
        installMarkers(state, ...rest);
    };
    run('heat-exposure-gis.js');
    await new Promise(done => setImmediate(done));
    if (el('gisDownload').href) URL.revokeObjectURL(el('gisDownload').href);
    if (!['base', 'structure'].includes(failure) && errors.length) throw errors[0][1];
    return {el, state, markers, points};
}

test('七个代理点在两种显示下回到原格，点标记边缘和键盘选择不落入邻格', async () => {
    const {el, state, markers, points} = await start();
    assert.equal(el('gisToggleFacilities').disabled, false);
    assert.equal(el('gisFacilitiesControl').hidden, false);
    assert.equal(markers.length, 7);
    el('gisToggleFacilities').checked = true;
    el('gisToggleFacilities').events.change();
    const wrong = points.filter(p => model.indexAt(state.rectifiedCells, {lng: p.lon, lat: p.lat}) !== state.cellById.get(p.cell_id));
    assert.deepEqual(wrong.map(p => p.cell_id).sort(), ['h28v06-r0074-c0139', 'h28v06-r0087-c0164']);
    for (const mode of ['rectified', 'native', 'rectified']) {
        el(mode).events.click({stopPropagation() {}});
        for (const [i, marker] of markers.entries()) {
            const {lat, lon, cell_id} = points[i];
            const [y, x] = marker.position;
            const cells = mode === 'native' ? state.cells : state.rectifiedCells;
            const index = model.indexAt(cells, {lng: x, lat: y});
            assert.equal(index, state.cellById.get(cell_id));
            if (mode === 'native') assert.deepEqual([y, x], [lat, lon]);
            assert.equal(marker.options.bubblingMouseEvents, false);
            const originalEvent = {};
            marker.events.click({originalEvent});
            assert.equal(originalEvent.stopped, true);
            assert.equal(el('gisCellId').textContent, cell_id);
            const node = marker.getElement();
            assert.equal(node['data-cell'], cell_id);
            state.selectedIndex = -1;
            node.onkeydown({key: 'Enter', preventDefault() {}, stopPropagation() {}});
            assert.equal(state.selectedIndex, index);
        }
    }
});

test('两图默认断点与服务器一致，换方法和样本后说明、中位数与重合数一起变化', async () => {
    const {el, state} = await start();
    const fields = state.metadata.layers;
    assert.deepEqual([...fields.hvi_intensity_score.breaks], [4.16, 33.04, 38.44, 42.42, 46.48, 50.65, 74.51]);
    assert.deepEqual([...fields.risk_burden_score.breaks], [6.02, 33.28, 40.75, 45.81, 50.25, 55.28, 93.19]);
    assert.match(el('dcSummary').textContent, /重合 17 格/);
    assert.match(fields.risk_burden_score.definition, /估计量档位/);
    function change(key, value) {
        el('dc-' + key).value = value;
        el('dc-' + key).events.change();
    }
    change('method', 'no_surface');
    assert.match(el('dcSummary').textContent, /重合 13 格/);
    assert.match(el('gisActiveDefinition').textContent, /各占 50%，去掉地表项/);
    assert.doesNotMatch(fields.risk_burden_score.definition, /建成区|树木/);
    change('method', 'fixed');
    change('access', 'combine');
    assert.match(el('dcSummary').textContent, /重合 61 格/);
    assert.match(el('gisActiveDefinition').textContent, /原分占 80%.*路程 20%.*40 公里/);
    change('start', 'settlements');
    change('water', 'short');
    change('method', 'historical');
    assert.equal(fields.hvi_intensity_score.valid_cells, 200);
    const sorted = state.sortedValues.get('hvi_intensity_score');
    assert.ok(Math.abs((sorted[99] + sorted[100]) / 2 - 46.584084755) < 1e-9);
    assert.equal(fields.hvi_intensity_score.median, 46.58);
    assert.equal(el('gisLegend').children[2].children[1].textContent, '中位 46.6');
    assert.match(el('gisActiveDefinition').textContent, /固定参照秩.*开立方/);
    assert.match(fields.risk_burden_score.definition, /估计量原值排序/);
});

test('底图验证或结构失败后没有统计、通过标识、下载和参考点', async () => {
    for (const failure of ['base', 'structure']) {
        const {el, markers} = await start({failure});
        assert.equal(el('heatExposureGisApp').dataset.verification, 'failed');
        for (const key of ['gisBaseVerified', 'gisDownload', 'gisStatLine', 'gisFacilitiesControl', 'dcScenario']) {
            assert.equal(el(key).hidden, true);
        }
        assert.equal(el('gisDownload').href, undefined);
        assert.equal(markers.length, 0);
    }
});

test('融合包载入失败或参考点格号不符时隐藏叠加入口，保留有效基础图', async () => {
    for (const input of [{failure: 'fusion'}, {wrongCell: true}]) {
        const {el, markers} = await start(input);
        assert.equal(el('gisFacilitiesControl').hidden, true);
        assert.equal(el('gisToggleFacilities').disabled, true);
        assert.equal(el('heatExposureGisApp').dataset.verification, 'passed');
        assert.equal(el('gisBaseVerified').hidden, false);
        assert.match(el('gisDownload').href, /^blob:/);
        assert.equal(markers.length, 0);
        assert.equal(el('dcScenario').hidden, input.failure === 'fusion');
        if (input.failure === 'fusion') assert.equal(el('.dc-method').hidden, true);
    }
});

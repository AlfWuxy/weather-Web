'use strict';

const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { writeFile } = require('node:fs/promises');
const { join } = require('node:path');
const { origin, inside, waitForFocus } = require('./page.cjs');

const legacyGis = '/heat-exposure-gis?ui=legacy';
const invalidGis = legacyGis + '&ui_qa_invalid=1';

function heatExposureSample() {
    const fields = [
        ['age65_share_pct', '合成人口比例', 25, '%'], ['q3_lst_c_mean', '合成地表温度', 28, '°C'],
        ['q3_coverage_pct', '合成观测覆盖', 50, '%'], ['tree_cover_pct', '合成树木', 10, '%'],
        ['built_up_pct', '合成建成区', 20, '%'], ['permanent_water_pct', '合成水域', 5, '%'],
        ['mean_elevation_m', '合成高程', 60, 'm'],
    ];
    const fingerprints = ['duchang_boundary.geojson', 'cell_universe.csv', 'independent_validation_report.json',
        'cell_observation_summary.csv'].map(logical_name => ({
        logical_name, sha256: createHash('sha256').update('qa:' + logical_name).digest('hex'),
    }));
    const layers = Object.fromEntries(fields.map(([field, label, value, unit]) => [field, {
        label, short_label: label, unit, digits: 1, source: '合成来源', definition: label + '的合成定义',
        min: value, median: value, max: value, missing_cells: field === 'age65_share_pct' ? 1 : 0,
        breaks: Array(7).fill(value), palette: ['#def', '#cdd', '#acc', '#8bb', '#6aa', '#499'],
    }]));
    const polygon = (properties, ring) => ({
        type: 'Feature', properties, geometry: { type: 'Polygon', coordinates: [[...ring, ring[0]]] },
    });
    const boundary = polygon({ feature_type: 'study_boundary' }, [[0, 0], [.08, 0], [.08, .04], [0, .04]]);
    const cells = [.02, .06].map((x, i) => polygon({
        ...Object.fromEntries(fields.map(([field, , value]) => [field, value])),
        feature_type: 'modis_cell', cell_id: 'qa-cell-' + (i + 1), center_lon_wgs84: x, center_lat_wgs84: .02,
        age65_share_pct: i ? null : 25, q3_dates: 1, local_available_dates: 2,
        modis_tile: 'qa-tile', modis_row_0based: 0, modis_col_0based: i,
    }, [[x - .003, .025], [x + .007, .025], [x + .003, .015], [x - .007, .015]]));
    return { type: 'FeatureCollection', features: [boundary, ...cells], metadata: {
        layers, spatial_definition: { county_center_cells: 2, positive_population_support_cells: 1,
            native_sphere_radius_m: 6371000, native_nominal_resolution_m: 1000,
            display_geometry: { default_mode: 'rectified', available_modes: ['rectified', 'native'],
                native_geometry_preserved: true, rectified_geometry_analysis_use: false } },
        quality_summary: { independent_validation: 'pass', hard_failures: 0, q3_valid_cell_days: 2 },
        study_period: { start: '2000-06-01', end: '2000-06-02', local_frozen_scenes: 2 },
        schema_version: 'qa', generated_at_utc: '2000-06-03', input_fingerprints: fingerprints,
    } };
}

async function closedHeatData(page) {
    const download = page.locator('.gis-download-link');
    assert.ok(await download.isHidden(), '未核验的数据下载入口仍可见');
    assert.equal(await download.getAttribute('href'), null, '未核验的数据已有下载链接');
    assert.ok(await page.locator('#gisFingerprints').isHidden());
    const controls = page.locator('#gisLayerSelect, [data-geometry-mode], #gisResetView, #gisPreviousCell, ' +
        '#gisNextCell, #gisZoomCell, #gisFingerprintToggle, #gisTableToggle, #gisTableSearch');
    assert.equal(await controls.count(), 10);
    assert.deepEqual(await controls.evaluateAll(items => items.filter(el => !el.disabled).map(el => el.id || el.textContent)),
        [], '尚未校验的数据或地图控件可以操作');
    assert.ok(await page.locator('#gisMap').evaluate(el => el.inert));
}

async function heatDownloadAndFingerprints(page, sample) {
    const link = page.getByRole('link', { name: '下载 GeoJSON' });
    const href = await page.locator('#heatExposureGisApp').getAttribute('data-geojson-url');
    assert.equal(await link.getAttribute('href'), href);
    assert.ok(new URL(href, origin).searchParams.get('v'), '下载需使用版本化资源');
    const [file] = await Promise.all([page.waitForEvent('download'), link.click()]);
    assert.equal(file.url(), new URL(href, origin).href);
    assert.equal(file.suggestedFilename(), 'duchang_heat_exposure_cells.geojson');
    assert.equal(await file.failure(), null);
    const chunks = [];
    for await (const chunk of await file.createReadStream()) chunks.push(chunk);
    assert.deepEqual(JSON.parse(Buffer.concat(chunks).toString('utf8')), sample, '下载内容应为原生合成网格');
    await file.delete();
    const fingerprint = page.locator('#gisFingerprintToggle');
    await fingerprint.press('Enter');
    const rows = page.locator('#gisFingerprints .gis-fingerprint-row');
    assert.deepEqual(await rows.evaluateAll(items => items.map(row => ({
        logical_name: row.querySelector('strong').textContent, sha256: row.querySelector('code').textContent,
    }))), sample.metadata.input_fingerprints);
    assert.equal(await fingerprint.getAttribute('aria-expanded'), 'true');
    await fingerprint.press('Space');
    assert.ok(await page.locator('#gisFingerprints').isHidden());
}

// 每份损坏样本只准出现一条对应的固定校验描述，其他异常由入口统一报告。
const pendingRejections = new WeakMap();

function consumeGisRejection(page, message) {
    if (page.url() !== origin + invalidGis || message.args().length !== 1
        || pendingRejections.get(page) !== message.text()) return false;
    return pendingRejections.delete(page);
}

async function unavailableHeatData(page, readings, reason) {
    const expected = '热暴露 GIS 初始化失败：' + reason;
    pendingRejections.set(page, expected);
    try {
        const [error, response] = await Promise.all([
            page.waitForEvent('console', msg => msg.type() === 'error'),
            page.goto(origin + invalidGis),
        ]);
        assert.equal(response.status(), 200);
        assert.equal(error.text(), expected);
        assert.ok(!pendingRejections.has(page), '未收到唯一且不含额外参数的 GIS 校验诊断');
    } finally {
        pendingRejections.delete(page);
    }
    await page.locator('#gisMapFallback').getByText('GIS 数据载入失败').waitFor();
    assert.equal(await page.locator('#gisMap canvas').count(), 0);
    assert.equal(await page.locator('#gisDataTableBody tr').count(), 0);
    await closedHeatData(page);
    assert.equal(await page.locator('#gisFingerprints .gis-fingerprint-row').count(), 0);
    assert.equal(await page.locator('#gisMapLayerTitle').textContent(), '');
    assert.equal(await page.locator('#gisTableToggle').innerText(), '数据表不可用');
    assert.deepEqual(await readings.allInnerTexts(), [], '校验失败仍显示复核状态或读数');
    assert.ok(await page.getByRole('link', { name: 'NASA Aqua MYD11A1' }).isVisible());
}

async function heatDataWithoutMap(page, sample, readings) {
    const leaflet = url => url.origin === origin && url.pathname === '/static/vendor/leaflet/dist/leaflet.js';
    const boundary = sample.features[0].geometry;
    const cell = sample.features[1].geometry;
    // 县界可以是三角形、多面或含高程；原生网格必须保持自己的四角。
    const triangle = [[0, 0], [.16, 0], [0, .12], [0, 0]];
    const multipart = { type: 'MultiPolygon', coordinates: [[triangle.map(point => [...point, 20])]] };
    sample.features[0].geometry = multipart;
    await page.route(leaflet, route => route.fulfill({ contentType: 'application/javascript', body: '' }));
    try {
        await page.goto(origin + legacyGis);
        await page.locator('#gisMapFallback').getByText('地图组件暂时无法载入').waitFor();
        assert.ok(await page.locator('#gisMap').evaluate(el => el.inert));
        for (const el of await page.locator('[data-geometry-mode], #gisResetView, #gisZoomCell').all()) {
            assert.ok(await el.isDisabled());
        }
        assert.ok(await page.getByRole('link', { name: '下载 GeoJSON' }).isVisible());
        assert.ok(await page.locator('#gisFingerprintToggle').isEnabled());
        await page.locator('#gisTableToggle').press('Enter');
        assert.equal(await page.locator('#gisDataTableBody tr').count(), 2);
        const empty = { type: 'Polygon', coordinates: [] };
        sample.features[0].geometry = empty;
        await unavailableHeatData(page, readings, 'GeoJSON 研究边界几何无效');
        sample.features[0].geometry = multipart;
        sample.features[1].geometry = empty;
        await unavailableHeatData(page, readings, 'GeoJSON 原生网格几何无效');
        sample.features[1].geometry = { type: 'Polygon', coordinates: [triangle] };
        await unavailableHeatData(page, readings, 'GeoJSON 原生网格几何无效');
    } finally {
        sample.features[0].geometry = boundary;
        sample.features[1].geometry = cell;
        await page.unroute(leaflet);
    }
}

async function invalidHeatExposure(page, sample, readings) {
    const original = sample.metadata;
    const valid = original.input_fingerprints;
    const report = changes => ({ quality_summary: { ...original.quality_summary, ...changes } });
    const firstWith = fields => [{ ...valid[0], ...fields }, ...valid.slice(1)];
    const badInputs = [[], firstWith({ sha256: '' }), firstWith({ sha256: 'z'.repeat(64) }),
        firstWith({ logical_name: valid[1].logical_name }), firstWith({ logical_name: 'qa-unknown.csv' })];
    const reportError = 'GeoJSON 缺少通过的独立复核结果';
    const nativeBoundary = sample.features[0].geometry;
    const nativeCell = sample.features[1].geometry;
    const empty = { type: 'Polygon', coordinates: [] };
    const badCell = coordinates => ({ type: 'Polygon', coordinates: [coordinates] });
    const cellError = 'GeoJSON 原生网格几何无效';
    // 原生几何有效时，仍须拒绝跨越极点或舍入后没有面积的正交显示。
    const first = sample.features[1].properties;
    const boundsError = 'GeoJSON 正交网格边界无效';
    try {
        sample.features[1].properties = { ...first, center_lat_wgs84: 90 };
        await unavailableHeatData(page, readings, boundsError);
    } finally {
        sample.features[1].properties = first;
    }
    for (const [reason, change, boundary = nativeBoundary, cell = nativeCell] of [
        [boundsError, { spatial_definition: { ...original.spatial_definition, native_nominal_resolution_m: 0.000001 } }],
        ['GeoJSON 网格数与元数据不一致', { spatial_definition: { ...original.spatial_definition, county_center_cells: 3 } }],
        [reportError, report({ independent_validation: 'fail' })], [reportError, report({ hard_failures: 1 })],
        [reportError, report({ independent_validation: undefined })],
        ...badInputs.map(inputs => ['GeoJSON 生成输入指纹不完整或无效', { input_fingerprints: inputs }]),
        ['GeoJSON 研究期无效', { study_period: { ...original.study_period, end: null } }],
        ['GeoJSON 统计摘要无效', report({ q3_valid_cell_days: null })],
        ['GeoJSON 研究边界几何无效', {}, empty],
        ['GeoJSON 研究边界几何无效', {}, { type: 'MultiPolygon', coordinates: [[]] }],
        [cellError, {}, nativeBoundary, empty],
        [cellError, {}, nativeBoundary, badCell([[0, 0], [1, 0], [0, 1], [0, 0]])],
        [cellError, {}, nativeBoundary, badCell([[0, 0], [1, 0], [0, 1], [1, 0], [0, 0]])],
        [cellError, {}, nativeBoundary, { type: 'Polygon', coordinates: [...nativeCell.coordinates, ...nativeCell.coordinates] }],
        [cellError, {}, nativeBoundary, badCell([[0, 0], [1, 0], [1, 1], [0, 1], [0, .1]])],
        [cellError, {}, nativeBoundary, badCell([[181, 0], [1, 0], [1, 1], [0, 1], [181, 0]])],
        [cellError, {}, nativeBoundary, badCell([[0, 91], [1, 0], [1, 1], [0, 1], [0, 91]])],
        [cellError, {}, nativeBoundary, badCell([[0, 0, null], [1, 0, 2], [1, 1, 2], [0, 1, 2], [0, 0, null]])],
        [cellError, {}, nativeBoundary, { type: 'MultiPolygon', coordinates: [nativeCell.coordinates] }],
    ]) {
        sample.metadata = { ...original, ...change };
        sample.features[0].geometry = boundary;
        sample.features[1].geometry = cell;
        await unavailableHeatData(page, readings, reason);
    }
}

async function legacyHeatExposure(page) {
    const sample = heatExposureSample();
    await writeFile(join(process.env.TMPDIR, 'qa-gis-cells.geojson'), JSON.stringify(sample), { mode: 0o600 });
    const readings = page.locator('.gis-status--pass:visible, .gis-statline strong:visible, #gisCellId:visible, ' +
        '#gisPrimaryValue:visible, #gisMetricList dd:visible, #gisMapPeriod:visible, #gisMapLayerTitle:visible');
    const geojson = url => url.origin === origin && url.pathname === '/static/data/gis/duchang_heat_exposure_cells.geojson';
    let loadingCheck;
    await page.route(geojson, async route => {
        if (!route.request().headers().accept?.includes('application/geo+json')) return route.continue();
        // 在首个合成响应发出前记录加载状态。即使断言失败，也要完成这次响应。
        if (!loadingCheck) {
            loadingCheck = (async () => {
                assert.ok(await page.locator('#gisMapLoading').isVisible());
                await closedHeatData(page);
                assert.deepEqual(await readings.allInnerTexts(), [], '响应抵达前显示了读数或通过状态');
            })().then(() => null, error => error);
        }
        await loadingCheck;
        // 保存本地 Leaflet 实例，用公开接口读取实际加入地图的多边形。
        await page.evaluate(() => window.L?.Map.addInitHook(function () { window.qaHeatMap = this; }));
        await route.fulfill({ json: sample });
    });
    const polygons = () => page.evaluate(() => {
        const panes = { cellPane: [], selectionPane: [] };
        window.qaHeatMap.eachLayer(layer => {
            if (layer instanceof L.Polygon && panes[layer.options.pane]) {
                panes[layer.options.pane].push(layer.toGeoJSON(9).geometry.coordinates[0]);
            }
        });
        return panes;
    });
    const map = page.locator('#gisMap');
    const params = () => new URL(page.url()).searchParams;
    const native = page.getByRole('button', { name: '原生', exact: true });
    const rectified = page.getByRole('button', { name: '正交', exact: true });
    const popover = page.locator('.yl-metric-popover');
    const size = page.viewportSize();
    try {
        assert.equal((await page.goto(origin + legacyGis)).status(), 200);
        await map.locator('.leaflet-cell-pane canvas').waitFor();
        assert.ok(loadingCheck, '没有检查首个 GeoJSON 响应前的控件');
        assert.ifError(await loadingCheck);
        assert.ok(await page.getByText('独立复核程序通过', { exact: true }).isVisible());
        assert.equal(await page.locator('#gisMapPeriod').innerText(), '2000–2000 JJA');
        assert.equal(await page.locator('#gisStatCellCount').innerText(), '2');
        assert.equal(await page.locator('#gisPrimaryValue').innerText(), '25.0%');
        await heatDownloadAndFingerprints(page, sample);
        const squares = await polygons();
        assert.equal(squares.cellPane.length, 2);
        for (const [nw, ne, se, sw] of squares.cellPane) {
            assert.deepEqual([nw[0], nw[1], se[0], se[1]], [sw[0], ne[1], ne[0], sw[1]], '显示格的边未与经纬轴对齐');
            assert.ok(ne[0] > nw[0] && nw[1] > sw[1]);
        }
        assert.deepEqual(squares.selectionPane, [squares.cellPane[0]], '高亮应跟随正交显示格');
        assert.equal(await page.locator('#gisLegend .gis-legend-ramp i').count(), 1);
        assert.match(await page.locator('#gisLegend').innerText(), /并列断点已合并为 1 类/);

        const items = page.locator('#gisLayerButtons').getByRole('listitem');
        assert.equal(await items.count(), 7);
        const primary = page.locator('#gisPrimaryInfo button');
        await primary.click();
        await popover.getByRole('link', { name: /查看完整计算方法/ }).waitFor();
        assert.equal(await popover.locator('a').getAttribute('href'), '/transparency#gis-age65-share');
        // 按钮即将替换，移开鼠标以免新按钮因真实悬停再次打开。
        await page.mouse.move(1, 1);
        const ageButton = await primary.elementHandle();
        const temperature = items.getByRole('button', { name: '合成地表温度 合成来源', exact: true });
        await temperature.press('Enter');
        await popover.waitFor({ state: 'detached' });
        assert.ok(await ageButton.evaluate(el => !el.isConnected && !bootstrap.Popover.getInstance(el)));
        assert.equal(await temperature.getAttribute('aria-pressed'), 'true');
        assert.equal(await page.locator('#gisPrimaryValue').innerText(), '28.0 °C');
        assert.equal(params().get('layer'), 'q3_lst_c_mean');
        await primary.press('Enter');
        await popover.getByText('Aqua 白天晴空地表温度均值', { exact: true }).waitFor();
        await native.press('Space');
        await popover.waitFor({ state: 'detached' });
        assert.equal(await primary.getAttribute('aria-expanded'), 'false');
        assert.equal(await native.getAttribute('aria-pressed'), 'true');
        assert.equal(await rectified.getAttribute('aria-pressed'), 'false');
        assert.equal(await page.locator('#heatExposureGisApp').getAttribute('data-active-geometry'), 'native');
        assert.equal(await page.locator('#gisCellGeometryMode').innerText(), '原生几何');
        assert.equal(params().get('geometry'), 'native');
        const rings = sample.features.slice(1).map(cell => cell.geometry.coordinates[0].map(
            ([x, y]) => [Number(x.toFixed(9)), y]));
        assert.deepEqual(await polygons(), { cellPane: rings, selectionPane: [rings[0]] });

        await page.locator('#gisTableToggle').press('Enter');
        await waitForFocus(page, '#gisTableSearch');
        await page.keyboard.type('qa-cell-2');
        const row = page.locator('#gisDataTableBody').getByRole('row');
        assert.equal(await row.count(), 1);
        assert.match(await row.innerText(), /无正人口支持/);
        await row.getByRole('button', { name: 'qa-cell-2' }).press('Enter');
        assert.equal(await page.locator('#gisCellId').innerText(), 'qa-cell-2');
        assert.equal(params().get('cell'), 'qa-cell-2');
        assert.deepEqual((await polygons()).selectionPane, [rings[1]]);
        assert.ok(await page.locator('#gisNextCell').isDisabled());
        await page.reload();
        await map.locator('.leaflet-cell-pane canvas').waitFor();
        assert.equal(await native.getAttribute('aria-pressed'), 'true');
        assert.equal(await page.locator('#gisCellId').innerText(), 'qa-cell-2');
        assert.equal(await page.locator('#gisPrimaryValue').innerText(), '28.0 °C');
        assert.deepEqual((await polygons()).selectionPane, [rings[1]]);
        await rectified.press('Enter');
        assert.deepEqual(await polygons(), { cellPane: squares.cellPane, selectionPane: [squares.cellPane[1]] });
        assert.equal(params().get('geometry'), 'rectified');

        await primary.click();
        await popover.waitFor();
        await page.mouse.move(1, 1);
        const oldWidth = await map.evaluate(el => {
            // Leaflet 自身也处理窗口缩放，同时观测 GIS 约定的无平移重测。
            const map = window.qaHeatMap;
            const measure = map.invalidateSize;
            map.invalidateSize = function (options) {
                const result = measure.call(this, options);
                if (options?.pan === false) window.qaMeasuredWithoutPan = true;
                return result;
            };
            return el.clientWidth;
        });
        await page.setViewportSize({ width: size.width - 160, height: size.height });
        await popover.waitFor({ state: 'detached' });
        await page.waitForFunction(before => {
            const map = window.qaHeatMap;
            return window.qaMeasuredWithoutPan && map.getSize().x === map.getContainer().clientWidth && map.getSize().x !== before;
        }, oldWidth);

        await heatDataWithoutMap(page, sample, readings);
        await invalidHeatExposure(page, sample, readings);
    } catch (error) {
        const open = await page.locator('[data-metric-info][aria-expanded="true"]').evaluateAll(buttons =>
            buttons.map(btn => btn.parentElement.id + ' ' + btn.dataset.metricInfo));
        if (open.length) error.message += '，当前指标弹窗 ' + open.join('、');
        throw error;
    } finally {
        await page.unroute(geojson);
        await page.setViewportSize(size);
    }
}

function workbenchSample(geojson, geometryBytes) {
    const levels = ['#ced', '#fe9', '#fb7', '#d66', '#823'].map((color, level) => ({
        level, label: '合成等级' + level, color,
    }));
    return {
        metadata: {
            daily: { hazard_levels: levels }, score_method: { levels }, stability: { stable_span_pct: 20 },
            generated_at_utc: '2000-06-03', schema_version: 'qa', counts: { scored_cells: 1, water_masked_cells: 0 },
            input_fingerprints: [{ logical_name: 'duchang_heat_exposure_cells.geojson',
                sha256: createHash('sha256').update(geometryBytes).digest('hex') }],
            sources: [],
        },
        cells: {
            cell_id: geojson.features.filter(f => f.properties.feature_type === 'modis_cell').map(f => f.properties.cell_id),
            land: [1, 1], scored: [1, 0], score: [67, null], level: [3, null], bivariate: ['b2', null],
            township: [null, null], township_method: [null, null], facility: [null, null], facility_km: [null, null],
            hazard_pct: [67, null], exposure_pct: [67, null], vulnerability_pct: [67, null],
            shade_deficit_pct: [67, null], built_pct: [67, null], access_pct: [67, null],
            gi_z: [0, null], gi_bin: [0, null], top_pct: [10, null], top_pct_p05: [8, null], top_pct_p95: [12, null],
        },
        townships: { type: 'FeatureCollection', features: [] }, facilities: [],
    };
}

async function heatRiskWorkbench(page) {
    const geojson = heatExposureSample();
    const geometryBytes = JSON.stringify(geojson);
    const notice = '本轮合成数据未提供预报';
    const fixtures = new Map([
        ['/static/data/gis/duchang_heat_exposure_cells.geojson', { contentType: 'application/geo+json', body: geometryBytes }],
        ['/static/data/gis/duchang_heat_risk_workbench.json', { json: workbenchSample(geojson, geometryBytes) }],
        ['/heat-exposure-gis/daily.json', { json: { forecast_status: 'unavailable', forecast_notice: notice, days: [] } }],
        // 走真实的地图组件缺席分支，避免初始化默认矢量底图时发起外部瓦片请求。
        ['/static/vendor/leaflet/dist/leaflet.js', { contentType: 'application/javascript', body: '' }],
    ]);
    const localFixture = url => url.origin === origin && fixtures.has(url.pathname);
    const served = [];
    await page.route(localFixture, route => {
        const path = new URL(route.request().url()).pathname;
        served.push(path);
        return route.fulfill(fixtures.get(path));
    });
    try {
        const url = origin + '/heat-exposure-gis';
        const response = await page.goto(url);
        assert.equal(response?.status(), 200);
        assert.equal(response.url(), url);
        const app = page.locator('#heatRiskWorkbench');
        assert.equal(await app.count(), 1, '未指定 ui 时应打开热风险工作台');
        await page.locator('#hrwForecastSource').filter({ hasText: notice }).waitFor();
        assert.deepEqual(served.sort(), [...fixtures.keys()].sort(), '工作台未逐一加载本轮合成资源');
        const landed = new URL(page.url());
        assert.equal(landed.origin + landed.pathname, url);
        assert.equal(landed.searchParams.has('ui'), false);
        assert.equal(landed.searchParams.get('cell'), 'qa-cell-1');

        const matrix = await app.evaluate(el => JSON.parse(el.dataset.dailyLevels));
        assert.deepEqual(matrix, [[0, 0, 0, 0, 0], [1, 1, 1, 2, 2], [1, 1, 2, 3, 3], [2, 2, 3, 4, 4], [3, 3, 4, 4, 4]]);
        const table = page.getByRole('table', { name: '逐日风险矩阵' });
        assert.deepEqual((await table.locator('thead th').allTextContents()).slice(1), ['0–1 较低/轻度', '2 中度', '3–4 高/极高']);
        const rows = await table.locator('tbody tr').evaluateAll(items => items.map(row => [
            row.querySelector('th').innerText, ...[...row.querySelectorAll('td')].map(cell => cell.innerText),
        ]));
        assert.deepEqual(rows, matrix.map((row, hazard) => [
            hazard + ' 合成等级' + hazard, ...row.slice(1, 4).map(level => level + ' 级'),
        ]), '方法表的 5 行和 3 个代表等级应与页面收到的矩阵一致');

        assert.equal(await page.locator('#hrwScore').innerText(), '67');
        const fallback = page.locator('#hrwMapFallback');
        assert.ok(await fallback.getByText('巡访清单与乡镇表仍可使用。', { exact: true }).isVisible());
        assert.ok(await page.locator('#hrwLayerTabs [data-layer="daily"]').isDisabled());
        assert.equal(await page.locator('#hrwLayerTabs [data-layer="score"]').getAttribute('aria-pressed'), 'true');
        const { width, height } = page.viewportSize();
        for (const selector of ['#hrwTitle', '#hrwDailyChip', '#hrwPriorityList .hrw-empty', '#hrwActionCard .hrw-action-title']) {
            const message = page.locator(selector + ':visible');
            await message.scrollIntoViewIfNeeded();
            assert.ok(inside(await message.boundingBox(), width, height), selector + ' 的未知提示未落入视口');
            assert.equal(await message.innerText(), '风险暂不可判定', selector);
        }
        assert.equal(await page.locator('#hrwPriorityList button').count(), 0);
    } catch (error) {
        error.message += '\n已接管的合成路径 ' + (served.join('、') || '无');
        throw error;
    } finally {
        await page.unroute(localFixture);
    }
}

module.exports = { legacyHeatExposure, heatRiskWorkbench, consumeGisRejection };

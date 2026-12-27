'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const metric = fs.readFileSync(path.join(__dirname, '../static/js/metric-explanations.js'), 'utf8');
const geometry = fs.readFileSync(path.join(__dirname, '../static/js/heat-grid-geometry.js'), 'utf8');
const gis = fs.readFileSync(path.join(__dirname, '../static/js/heat-exposure-gis.js'), 'utf8');
const grid = fs.readFileSync(path.join(__dirname, '../static/js/heat-risk-grid.js'), 'utf8');
const workbench = fs.readFileSync(path.join(__dirname, '../static/js/heat-risk-workbench.js'), 'utf8');

test('指标目录或按钮输入损坏时，告警只包含对应的解析操作', () => {
    class MetricButton {
        constructor() { this.dataset = {metricInfo: 'score', metricContext: '合成的非 JSON 输入'}; }
        addEventListener() {}
    }
    for (const [catalog, warning, expectedReady] of [
        ['合成的非 JSON 目录', '指标解释目录解析失败', undefined],
        ['{"score":{"title":"分数","summary":"说明"}}', '本次指标输入解析失败', '1'],
    ]) {
        const warnings = [];
        const button = new MetricButton();
        vm.runInNewContext(metric, {
            document: {getElementById: () => ({textContent: catalog}), querySelectorAll: () => [button]},
            window: {}, HTMLElement: MetricButton, bootstrap: {Popover: class {}},
            MutationObserver: class { observe() {} },
            console: {warn: (...args) => warnings.push(args)},
        });
        assert.deepEqual(warnings, [[warning]]);
        assert.equal(button.dataset.metricInfoReady, expectedReady);
    }
});

for (const [script, fallbackId, operation] of [
    [gis, 'gisMapFallback', '热暴露 GIS 初始化失败'],
    [workbench, 'hrwMapFallback', '热风险工作台初始化失败'],
]) {
    test(operation + '时显示降级提示，只记录操作名', async () => {
        const errors = [];
        const fallback = {hidden: true, querySelector: () => ({})};
        const element = {
            dataset: {geojsonUrl: '/synthetic/cells', workbenchUrl: '/synthetic/workbench'},
            addEventListener() {}, replaceChildren() {}, removeAttribute() {},
        };
        const context = vm.createContext({
            document: {getElementById: id => id === fallbackId ? fallback : element, querySelectorAll: () => []},
            window: {addEventListener() {}, location: {search: ''}}, URLSearchParams,
            fetch: async () => { throw new Error('GeoJSON 原生网格几何无效：合成请求内部标记'); },
            console: {error: (...args) => errors.push(args)},
        });
        vm.runInContext(geometry, context);
        if (script === workbench) vm.runInContext(grid, context);
        vm.runInContext(script, context);
        await new Promise(resolve => setImmediate(resolve));
        assert.deepEqual(errors, [[operation]]);
        assert.equal(fallback.hidden, false);
    });
}

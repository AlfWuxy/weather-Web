const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/js/history-analysis.js'), 'utf8');
const template = fs.readFileSync(path.join(__dirname, '../templates/analysis_history.html'), 'utf8');
const window = {};
vm.runInNewContext(source, { window });

const temperatures = [0, 5, null, -1, 8, 2, 5, 2];
const visits = [0, 0, 5, null, -1, 8, 2, 5];

function analyze(series, counts, days = counts.length) {
    return structuredClone(window.HistoryAnalysis.analyzeFactor(series, counts, days));
}

test('缺测日保留日历位置，零值参与散点、矩阵和滞后相关', () => {
    // 系数、分档和天数取自改动前模板在同一组合成日序列上的离线结果。
    const result = analyze(temperatures, visits);
    assert.deepEqual(result.correlations, [
        -0.463423748665829, 1, -0.9114654303752999, 0.32732683535398854,
        0.6449020216370243, -1, 1, ...Array(15).fill(null)
    ]);
    assert.equal(result.bestLag, 1);
    assert.equal(result.anomalyDays, 3);
    assert.deepEqual(result.points, [
        { x: 0, y: 0 }, { x: 5, y: 0 }, { x: 8, y: -1 },
        { x: 2, y: 8 }, { x: 5, y: 2 }, { x: 2, y: 5 }
    ]);
    assert.deepEqual(result.matrix, {
        high: { high: 0, medium: 0, low: 1 },
        medium: { high: 0, medium: 0, low: 1 },
        low: { high: 1, medium: 3, low: 0 }
    });
});

test('分布按各自全部有效值计算，散点和矩阵以日期标签为界', () => {
    const result = analyze(
        [0, false, '2', NaN, -Infinity, 2, null, 4, 8],
        [0, 4, 2, 7, 1, null, 3, 8, 8, 4], 6
    );
    assert.deepEqual(result.points, [{ x: 0, y: 0 }]);
    assert.deepEqual(result.matrix, {
        high: { high: 0, medium: 0, low: 0 },
        medium: { high: 0, medium: 0, low: 0 },
        low: { high: 0, medium: 1, low: 0 }
    });
    assert.equal(result.anomalyDays, 2);
    assert.deepEqual(result.correlations, [
        0.8660254037844385, 0.15404159684748153, 0.32732683535398854, 1, 1,
        ...Array(17).fill(null)
    ]);
});

test('滞后绝对值精确并列取首日，只在展示时舍入', () => {
    const tied = analyze([0, 1, 0, 1], [0, 1, 0, 1]);
    assert.deepEqual(tied.correlations.slice(0, 3), [1, -1, 1]);
    assert.equal(tied.bestLag, 0);
    assert.equal(tied.anomalyDays, 4);

    const close = analyze([0, 1, 2, 3], [0, 1, 2, 3.03]);
    assert.deepEqual(close.correlations.slice(0, 3).map(value => value.toFixed(3)), ['1.000', '1.000', '1.000']);
    assert.equal(close.bestLag, 2);
});

test('第 21 天恰有两对有效数值仍计算相关', () => {
    const weather = Array(24).fill(null);
    const counts = Array(24).fill(null);
    weather[0] = 0;
    weather[2] = 4;
    counts[21] = 8;
    counts[23] = 1;
    const result = analyze(weather, counts);
    assert.deepEqual(result.correlations, [...Array(21).fill(null), -1]);
    assert.equal(result.bestLag, 21);
    assert.equal(result.anomalyDays, 2);
    assert.deepEqual(result.points, []);
});

test('空、单点或常量序列没有可选滞后', () => {
    for (const [weather, counts] of [[[], []], [[1], [2]], [[5, 5, null], [2, 0, 4]]]) {
        const result = analyze(weather, counts);
        assert.deepEqual(result.correlations, Array(22).fill(null));
        assert.equal(result.bestLag, null);
        assert.equal(result.anomalyDays, 0);
    }
    assert.equal(analyze([0, 2], [0, 0]).bestLag, null);
});

test('页面换因子仅分析一次，拖动滑块复用原图、指标和矩阵', () => {
    const elements = new Map();
    const charts = new Map();
    const analyses = [];
    function element(id) {
        return {
            id, children: [], handlers: {}, style: {},
            value: id === 'factorSelect' ? 'temperature' : id === 'lagSlider' ? '7' : '',
            getContext() { return this; },
            set innerHTML(value) { this.children = []; },
            set textContent(value) { this.text = String(value); },
            get textContent() { return this.text; },
            appendChild(child) { this.children.push(child); },
            addEventListener(name, handler) { this.handlers[name] = handler; }
        };
    }
    const document = {
        querySelectorAll: () => [],
        createElement: element,
        getElementById(id) {
            if (!elements.has(id)) elements.set(id, element(id));
            return elements.get(id);
        }
    };
    class Chart {
        constructor(canvas, config) {
            this.data = config.data;
            this.updates = 0;
            charts.set(canvas.id, this);
        }
        destroy() { this.destroyed = true; }
        update() { this.updates += 1; }
    }
    const fixture = {
        dates: visits.map((_, i) => String(i)), temperatures, visits, humidities: [0, 10, 0, 10, 0, 10, 0, 10],
        temp_corr: 0.81234, hum_corr: null, temp_n: 17, hum_n: 0, community_filter: ''
    };
    const context = vm.createContext({ document, Chart, fixture, window: {}, fetch: () => new Promise(() => {}) });
    vm.runInContext(source, context);
    const api = context.window.HistoryAnalysis;
    const analyzeFactor = api.analyzeFactor;
    api.analyzeFactor = (...args) => {
        analyses.push(args[0]);
        return analyzeFactor(...args);
    };
    const scripts = template.split('{% block extra_js %}')[1];
    const asset = scripts.indexOf('js/history-analysis.js');
    assert.ok(asset >= 0 && asset < scripts.indexOf('<script>'));
    const inline = scripts.match(/<script>([\s\S]*?)<\/script>/)[1];
    vm.runInContext(inline.replace(/\{\{\s*(\w+)\|tojson\s*\}\}/g, 'fixture.$1'), context);
    assert.equal(vm.runInContext('typeof visits', context), 'undefined');
    const get = id => elements.get(id);
    assert.deepEqual(analyses, [fixture.temperatures]);
    assert.deepEqual(['kpiCorr', 'kpiCorrN', 'anomalyDays', 'bestLag', 'lagValue'].map(id => get(id).textContent),
        ['0.812', '17', '3', '1 天', '7']);

    context.renderHistoryNowcast({ timeline: [null, 0, 75].map((probability, i) => ({
        time: '2026-07-10T0' + i + ':00', precipitation_probability: probability
    })) });
    const frames = get('historyNowcast').children;
    assert.deepEqual(frames.map(row => row.children[0].children[1].textContent), ['--', '0%', '75%']);
    assert.equal(frames[0].children.length, 1);
    assert.equal(frames[1].children[1].children[0].style.width, '0%');
    assert.equal(frames[2].children[1].children[0].style.width, '75%');

    const lagChart = charts.get('lagChart');
    const scatterChart = charts.get('scatterChart');
    const originalRow = get('impactLikelihoodBody').children[0];
    const dataset = lagChart.data.datasets[0];
    const scores = dataset.data;
    assert.deepEqual([...scores].slice(0, 3), [-0.463, 1, -0.911]);
    for (const lag of [0, 21, 3]) {
        get('lagSlider').value = String(lag);
        get('lagSlider').handlers.input();
        assert.equal(get('lagValue').textContent, String(lag));
        assert.equal(charts.get('lagChart'), lagChart);
        assert.equal(charts.get('scatterChart'), scatterChart);
        assert.equal(dataset.data, scores);
        assert.equal(get('impactLikelihoodBody').children[0], originalRow);
        assert.deepEqual([...dataset.pointRadius], Array.from({ length: 22 }, (_, i) => i === lag ? 5 : 3));
        assert.deepEqual([...dataset.pointBackgroundColor], Array.from({ length: 22 }, (_, i) => i === lag ? '#c55555' : '#28628a'));
    }
    assert.equal(lagChart.updates, 3);
    assert.deepEqual(analyses, [fixture.temperatures]);

    get('factorSelect').value = 'humidity';
    get('factorSelect').handlers.change();
    assert.deepEqual(analyses, [fixture.temperatures, fixture.humidities]);
    assert.deepEqual(['kpiCorr', 'kpiCorrN', 'anomalyDays', 'bestLag', 'lagValue', 'scatterFactorBadge']
        .map(id => get(id).textContent), ['--', '0', '8', '6 天', '3', '因子：湿度']);
    assert.equal(lagChart.destroyed, true);
    assert.equal(scatterChart.destroyed, true);
    assert.equal(charts.get('lagChart').data.datasets[0].pointRadius[3], 5);
    assert.equal(charts.get('scatterChart').data.datasets[0].label, '湿度 vs 病例');
});

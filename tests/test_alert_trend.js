const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/js/alert-trend.js'), 'utf8');

function render(mode, trend, withChart = true) {
    let config;
    const canvas = { dataset: { alertTrend: mode }, getContext: () => canvas };
    const document = {
        getElementById: id => id === 'trendChart' ? canvas : null,
        addEventListener: (name, draw) => { if (name === 'DOMContentLoaded') draw(); }
    };
    class Chart {
        constructor(context, options) {
            assert.equal(context, canvas);
            config = structuredClone(options);
        }
    }
    vm.runInNewContext(source, { document, window: withChart ? { Chart } : {}, chartPayload: { trend } });
    return config;
}

test('两页保留各自的曲线顺序、配色和日期，零与缺测点原样传递', () => {
    const trend = {
        labels: ['12-31', '01-01'], alerts: [0, 3], hits: [0, 1],
        events: [1, null], warned_events: [0, 1]
    };
    const variants = [
        ['history', ['预警数', '命中预警', '实况超阈值事件'], '0.18'],
        ['accuracy', ['可核验预警', '命中预警', '观测事件', '被覆盖事件'], '0.10']
    ];
    const values = [trend.alerts, trend.hits, trend.events, trend.warned_events];
    const borders = ['#2563eb', '#16a34a', '#dc2626', '#f59e0b'];
    const rgb = ['37, 99, 235', '22, 163, 74', '220, 38, 38', '245, 158, 11'];
    for (const [mode, labels, alpha] of variants) {
        const { data, options, type } = render(mode, trend);
        assert.equal(type, 'line');
        assert.deepEqual(data.labels, trend.labels);
        assert.deepEqual(data.datasets, labels.map((label, i) => ({
            label, data: values[i], borderColor: borders[i], backgroundColor: `rgba(${rgb[i]}, ${alpha})`,
            pointRadius: 1.8, tension: 0.25
        })));
        assert.deepEqual(options, {
            maintainAspectRatio: false, responsive: true,
            scales: { y: { beginAtZero: true, ticks: { precision: 0 } }, x: { ticks: { maxTicksLimit: 16 } } }
        });
    }
});

test('空趋势与缺失序列保留空数组，图表库缺席时正常返回', () => {
    const { data } = render('history');
    assert.deepEqual(data.labels, []);
    assert.deepEqual(data.datasets.map(series => series.data), [[], [], []]);
    const accuracy = render('accuracy', { hits: [0] });
    assert.deepEqual(accuracy.data.datasets.map(series => series.data), [[], [0], [], []]);
    assert.equal(render('history', {}, false), undefined);
});

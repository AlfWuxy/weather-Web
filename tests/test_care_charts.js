const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/js/care-charts.js'), 'utf8');

function canvas(careChart, emptyState, data) {
    return {
        hidden: true,
        dataset: { careChart, emptyState, ...data },
        getContext(type) {
            assert.equal(type, '2d');
            return this;
        }
    };
}

function render(canvases, { library = true, onCreate } = {}) {
    const configs = new Map();
    const instances = new Map();
    const emptyStates = new Map(canvases.map(item => [
        item.dataset.emptyState, { hidden: false, textContent: '原空提示' }
    ]));
    class Chart {
        constructor(context, config) {
            assert.equal(context.hidden, false);
            this.ctx = context;
            this.canvas = context;
            instances.set(context, this);
            if (onCreate) onCreate(this);
            configs.set(context, config);
        }
        static getChart(item) { return instances.get(item); }
        destroy() {
            instances.delete(this.canvas);
            configs.delete(this.canvas);
        }
    }
    const document = {
        addEventListener(name, handler) {
            assert.equal(name, 'DOMContentLoaded');
            handler();
        },
        getElementById(id) { return emptyStates.get(id); },
        querySelectorAll(selector) {
            return canvases.filter(item => selector === 'canvas[data-care-chart="' + item.dataset.careChart + '"]');
        }
    };
    vm.runInNewContext(source, { document, window: library ? { Chart } : {} });
    return { configs, emptyStates, instances };
}

test('近期风险和确认独立触发双轴图，缺少风险时折线断开', () => {
    const riskOnly = canvas('trend', 'risk', { series: JSON.stringify([
        { date: '12-01' }, { date: '12-02', risk_value: 4 }
    ]) });
    const confirmedOnly = canvas('trend', 'confirmed', { series: '[{"date":"12-03","confirmed":1}]' });
    const { configs, emptyStates } = render([riskOnly, confirmedOnly]);
    assert.equal(configs.size, 2);
    assert.equal(emptyStates.get('risk').hidden, true);
    assert.equal(emptyStates.get('confirmed').hidden, true);

    const { data, options } = configs.get(riskOnly);
    const [risk, confirmed] = data.datasets;
    assert.deepEqual([...data.labels], ['12-01', '12-02']);
    assert.deepEqual([risk.type, risk.label, risk.yAxisID], ['line', '风险等级', 'y']);
    assert.deepEqual([confirmed.type, confirmed.label, confirmed.yAxisID], ['bar', '已提交确认', 'y1']);
    assert.deepEqual([...risk.data], [null, 4]);
    assert.deepEqual([...confirmed.data], [0, 0]);
    assert.deepEqual([...configs.get(confirmedOnly).data.datasets[1].data], [1]);
    const { y, y1 } = options.scales;
    assert.deepEqual([y.min, y.max, y.ticks.stepSize], [0, 4, 1]);
    assert.deepEqual([0, 1, 2, 3, 4].map(y.ticks.callback), ['', '低', '中', '高', '极']);
    assert.deepEqual([y1.min, y1.max, y1.ticks.stepSize, y1.position], [0, 1, 1, 'right']);
    assert.equal(y1.grid.drawOnChartArea, false);
    assert.deepEqual([0, 1].map(y1.ticks.callback), ['', '已提交确认']);
    assert.deepEqual([options.responsive, options.plugins.legend.position], [true, 'top']);
});

test('社区逐卡绘制，风险顺序固定，未确认数量最低为零', () => {
    const first = canvas('coverage', 'first', {
        risk: '{"极高":2,"高风险":1,"低风险":4}', confirmed: '{"低风险":1,"高风险":2}'
    });
    const second = canvas('coverage', 'second', { risk: '{"中风险":7}', confirmed: '{}' });
    const { configs, emptyStates } = render([first, second]);
    assert.equal(configs.size, 2);
    assert.equal(emptyStates.get('first').hidden, true);
    assert.equal(emptyStates.get('second').hidden, true);
    const { type, data, options } = configs.get(first);
    assert.equal(type, 'bar');
    assert.deepEqual([...data.labels], ['低风险', '中风险', '高风险', '极高']);
    const [confirmed, outstanding] = data.datasets;
    assert.deepEqual([confirmed.label, outstanding.label], ['已提交确认', '未提交确认']);
    assert.deepEqual([...confirmed.data], [1, 0, 2, 0]);
    assert.deepEqual([...outstanding.data], [3, 0, 0, 2]);
    assert.deepEqual([...configs.get(second).data.datasets[1].data], [0, 7, 0, 0]);
    assert.deepEqual([options.scales.x.stacked, options.scales.y.stacked, options.scales.y.beginAtZero], [true, true, true]);
    assert.deepEqual([options.responsive, options.plugins.legend.position], [true, 'top']);
});

test('无记录、全零和损坏的数据各自保留空提示', () => {
    const empty = [
        canvas('trend', 'empty', { series: '[]' }),
        canvas('trend', 'zero', { series: '[{"risk_value":0,"confirmed":0}]' }),
        canvas('trend', 'broken', { series: '[' }),
        canvas('coverage', 'noTotals', { risk: '{"低风险":0}', confirmed: '{"低风险":1}' }),
        canvas('coverage', 'noConfirmed', { risk: '{"中风险":2}' })
    ];
    const valid = canvas('coverage', 'valid', { risk: '{"中风险":2}', confirmed: '{}' });
    const { configs, emptyStates } = render([...empty, valid]);
    assert.equal(configs.size, 1);
    assert.ok(configs.has(valid));
    for (const item of empty) {
        assert.equal(item.hidden, true);
        assert.equal(emptyStates.get(item.dataset.emptyState).hidden, false);
    }
});

test('Chart.js 未加载时仅有数据的卡片显示图表暂不可用', () => {
    const trend = canvas('trend', 'trend', { series: '[{"risk_value":1}]' });
    const coverage = canvas('coverage', 'coverage', { risk: '{"高风险":2}', confirmed: '{}' });
    const empty = canvas('trend', 'empty', { series: '[]' });
    const { configs, emptyStates } = render([trend, coverage, empty], { library: false });
    assert.equal(configs.size, 0);
    for (const item of [trend, coverage, empty]) {
        assert.equal(item.hidden, true);
        const status = emptyStates.get(item.dataset.emptyState);
        assert.equal(status.hidden, false);
        assert.equal(status.textContent, item === empty ? '原空提示' : '图表暂不可用');
    }
});

test('单卡上下文或构造失败可恢复提示，其余社区继续绘制', () => {
    const cards = ['noContext', 'contextThrows', 'constructorThrows', 'unusable', 'working'].map(id =>
        canvas('coverage', id, { risk: '{"低风险":2}', confirmed: '{"低风险":1}' })
    );
    const [noContext, contextThrows, constructorThrows, unusable, working] = cards;
    noContext.getContext = () => null;
    contextThrows.getContext = () => { throw new Error('上下文不可用'); };
    const { configs, emptyStates, instances } = render(cards, { onCreate(chart) {
        if (chart.canvas === constructorThrows) throw new Error('测量失败');
        if (chart.canvas === unusable) chart.ctx = null;
    } });

    assert.deepEqual([...configs.keys()], [working]);
    assert.deepEqual([...instances.keys()], [working]);
    assert.equal(working.hidden, false);
    assert.equal(emptyStates.get('working').hidden, true);
    for (const failed of [noContext, contextThrows, constructorThrows, unusable]) {
        assert.equal(failed.hidden, true);
        const status = emptyStates.get(failed.dataset.emptyState);
        assert.equal(status.hidden, false);
        assert.equal(status.textContent, '图表暂不可用');
    }
});

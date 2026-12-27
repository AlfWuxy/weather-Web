'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const scripts = ['yilao-data-fx.js', 'yilao-data-fx-extra.js'].map(name =>
    fs.readFileSync(path.join(__dirname, '../static/js', name), 'utf8'));

function element(kind, attributes = {}, parts = {}) {
    const classes = new Set();
    return {
        dataset: { fx: kind, ...attributes }, style: {}, textContent: '', innerHTML: '',
        classList: {
            add: (...names) => names.forEach(name => classes.add(name)),
            remove: (...names) => names.forEach(name => classes.delete(name)),
            contains: name => classes.has(name),
        },
        querySelector: selector => parts[selector] || null,
        querySelectorAll: selector => parts[selector] || [],
    };
}

function container(widgets) {
    return {
        querySelectorAll(selector) {
            const kinds = selector.split(',').map(part => part.trim());
            return widgets.filter(el => kinds.includes('[data-fx]') ||
                kinds.includes('[data-fx="' + el.dataset.fx + '"]'));
        },
    };
}

function page(widgets, {
    reduced = false, legacyMedia = false, supportsObserver = true, loading = true, files = scripts,
    warn = (...args) => assert.fail(args.join(' ')),
} = {}) {
    const observers = [];
    const frames = new Map();
    let nextFrame = 0;
    const timers = new Map();
    let nextTimer = 0;
    let now = 0;
    class Observer {
        constructor(callback, options) {
            this.callback = callback;
            this.threshold = options.threshold;
            this.observed = new Set();
            this.observeCalls = 0;
            observers.push(this);
        }
        observe(target) { this.observeCalls += 1; this.observed.add(target); }
        unobserve(target) { this.observed.delete(target); }
    }
    const document = container(widgets);
    const ready = [];
    document.readyState = loading ? 'loading' : 'complete';
    document.addEventListener = (event, callback) => {
        assert.equal(event, 'DOMContentLoaded');
        ready.push(callback);
    };
    document.querySelector = selector => widgets.find(el => (el.id && '#' + el.id === selector) ||
        (el.dataset.fxGaugeTag && '[data-fx-gauge-tag="' + el.dataset.fxGaugeTag + '"]' === selector));
    const mediaListeners = new Set();
    const media = { matches: reduced };
    if (legacyMedia) {
        media.addListener = listener => mediaListeners.add(listener);
    } else {
        media.addEventListener = (event, listener) => {
            assert.equal(event, 'change');
            mediaListeners.add(listener);
        };
    }
    const window = { matchMedia: () => media };
    if (supportsObserver) window.IntersectionObserver = Observer;
    const context = vm.createContext({
        document, window, IntersectionObserver: Observer, performance: { now: () => now },
        requestAnimationFrame(callback) {
            frames.set(++nextFrame, callback);
            return nextFrame;
        },
        cancelAnimationFrame: id => frames.delete(id),
        setTimeout(callback, delay) {
            timers.set(++nextTimer, { time: now + delay, callback });
            return nextTimer;
        },
        clearTimeout: id => timers.delete(id),
        console: { warn },
    });
    files.forEach(script => vm.runInContext(script, context));
    document.readyState = 'complete';
    ready.forEach(callback => callback());
    function frame(at) {
        now = at;
        for (const id of [...frames.keys()]) {
            const callback = frames.get(id);
            if (callback) {
                frames.delete(id);
                callback(now);
            }
        }
    }
    function runTimers(until) {
        for (;;) {
            const next = [...timers].sort((left, right) => left[1].time - right[1].time)[0];
            if (!next || next[1].time > until) break;
            const [id, timer] = next;
            timers.delete(id);
            now = timer.time;
            timer.callback();
        }
        now = until;
    }
    return {
        fx: window.YilaoFx, observers, frames, timers, mediaListeners, frame, runTimers,
        setReduced(value) {
            media.matches = value;
            mediaListeners.forEach(listener => listener({ matches: value }));
        },
        intersect(target, isIntersecting = true) {
            observers.filter(observer => observer.observed.has(target))
                .forEach(observer => observer.callback([{ target, isIntersecting }]));
        },
        finishAnimations() {
            runTimers(now + 5000);
            frame(now);
        },
    };
}

// 合成三个现用组件的模板节点，曲线长度和管高均由本测试确定。
function temperatureWidgets() {
    const marker = element(), tip = element(), label = element();
    const horizontal = element('thermo-bar', { temp: '0', min: '-5', max: '40' }, {
        '.fx-thermo-marker': marker, '.fx-thermo-value': tip, '.fx-thermo-zone-tag': label,
    });
    horizontal.id = 'temperature';
    const tube = element(), mercury = element(), bulb = element(), value = element();
    tube.offsetHeight = 140;
    const vertical = element('thermometer', { temp: '27.5', min: '-5', max: '45' }, {
        '.fx-thermometer-tube': tube, '.fx-thermometer-mercury': mercury,
        '.fx-thermometer-bulb': bulb, '.fx-thermometer-info .v .num': value,
    });
    const line = element(), area = element();
    line.getTotalLength = () => 100;
    const spark = element('sparkline', {
        values: '[2,3,2]', bandMin: '1', bandMax: '4', anomalyIdx: '[2,40]',
    }, { '.fx-spark-line': line, '.fx-spark-area': area });
    return { horizontal, vertical, spark, marker, tip, label, mercury, bulb, value, line, area };
}

test('动效初始化失败仅记录所属脚本，其他组件继续显示', () => {
    const warnings = [];
    const broken = ['counter', 'thermo-bar'].map(kind => {
        const widget = element(kind);
        widget.querySelector = () => { throw new Error('合成组件内部标记'); };
        return widget;
    });
    const number = element();
    const counter = element('counter', { value: '18' }, { '.fx-num': number });
    page([...broken, counter], { reduced: true, warn: (...args) => warnings.push(args) });
    assert.deepEqual(warnings, [['[yilao-data-fx] init failed'], ['[fx-extra] init failed']]);
    assert.equal(number.textContent, '18');
});

test('空页面及未知类型不会创建观察器或排入动画', () => {
    for (const nodes of [[], [element('unknown')]]) {
        const env = page(nodes);
        env.fx.initAll();
        env.fx.initExtra();
        assert.equal(env.observers.length, 0);
        assert.equal(env.mediaListeners.size, 0);
        assert.equal(env.frames.size, 0);
        assert.equal(env.timers.size, 0);
    }
});

test('常用组件共用扩展观察器，反复绑定和视口外通知不会重复绘制', () => {
    const { horizontal, vertical, spark, tip, value, line } = temperatureWidgets();
    const widgets = [horizontal, vertical, spark];
    const env = page(widgets);
    env.fx.rebind();
    env.fx.initExtra();
    assert.equal(env.observers.length, 1);
    const [observer] = env.observers;
    assert.equal(observer.threshold, 0.1);
    assert.deepEqual([...observer.observed], widgets);
    assert.equal(observer.observeCalls, widgets.length);
    env.intersect(spark, false);
    assert.equal(spark.innerHTML, '');
    env.intersect(horizontal);
    assert.equal(env.frames.size, 1);
    env.intersect(vertical);
    env.intersect(spark);
    assert.equal(observer.observed.size, 0);
    assert.ok(env.frames.size > 0);
    env.finishAnimations();
    assert.equal(tip.textContent, '0°C');
    assert.equal(value.textContent, '27.5');
    assert.equal(line.style.strokeDashoffset, '0');
    env.fx.rebind();
    env.fx.initExtra();
    assert.equal(env.observers.length, 1);
    assert.equal(observer.observed.size, 0);
    assert.equal(observer.observeCalls, widgets.length);
    assert.equal(env.frames.size, 0);
    assert.equal(env.timers.size, 0);
});

test('减弱动态效果立即显示温度、区间、异常点，也支持两种更新参数', () => {
    const w = temperatureWidgets();
    const env = page([w.horizontal, w.vertical, w.spark], { reduced: true });
    assert.equal(w.tip.textContent, '0°C');
    assert.equal(w.label.textContent, '寒冷');
    assert.ok(Math.abs(parseFloat(w.marker.style.left) - 100 / 9) < 0.0001);
    assert.equal(w.mercury.style.height, '91px');
    assert.equal(w.value.textContent, '27.5');
    assert.match(w.spark.innerHTML, /class="fx-spark-band"/);
    assert.equal((w.spark.innerHTML.match(/class="fx-spark-anomaly"/g) || []).length, 1);
    assert.equal(w.line.style.strokeDashoffset, '0');
    assert.equal(w.area.classList.contains('fx-shown'), true);
    env.fx.update('#temperature', 35);
    env.fx.update(w.vertical, 40);
    assert.equal(w.tip.textContent, '35°C');
    assert.equal(w.label.dataset.zone, 'danger');
    assert.equal(w.value.textContent, '40.0');
    assert.equal(w.bulb.dataset.zone, 'danger');
    assert.equal(w.vertical.classList.contains('danger-active'), true);
    assert.deepEqual([env.frames.size, env.timers.size, env.observers.length], [0, 0, 0]);
});

test('横向温度条的入场首帧保留同帧更新后的坐标和标签', () => {
    const w = temperatureWidgets();
    const env = page([w.horizontal]);
    env.intersect(w.horizontal);
    assert.equal(w.marker.style.left, '0%');
    env.fx.update('#temperature', 35);
    const position = w.marker.style.left;
    assert.ok(Math.abs(parseFloat(position) - 100 * 40 / 45) < 0.0001);
    env.finishAnimations();
    assert.equal(w.marker.style.left, position);
    assert.equal(w.tip.style.left, position);
    assert.equal(w.tip.textContent, '35°C');
    assert.equal(w.label.textContent, '高温危险');
});

test('系统切为减少动态效果时，已排队的图表和计数器立即显示并解除观察', () => {
    for (const legacyMedia of [false, true]) {
        const w = temperatureWidgets();
        const number = element();
        const counter = element('counter', { value: '12' }, { '.fx-num': number });
        const widgets = [counter, w.horizontal, w.vertical, w.spark];
        const env = page(widgets, { legacyMedia });
        env.fx.rebind();
        env.fx.initExtra();
        env.intersect(w.spark, false);
        assert.equal(w.spark.innerHTML, '');
        const later = temperatureWidgets();
        widgets.push(later.spark);
        env.setReduced(true);
        assert.equal(number.textContent, '12');
        assert.equal(w.value.textContent, '27.5');
        assert.equal(w.tip.textContent, '0°C');
        assert.equal(w.line.style.strokeDashoffset, '0');
        assert.equal(w.area.classList.contains('fx-shown'), true);
        assert.equal(later.spark.innerHTML, '');
        assert.ok(env.observers.every(observer => observer.observed.size === 0));
        assert.deepEqual([env.frames.size, env.timers.size], [0, 0]);
        env.fx.update(w.horizontal, 35);
        assert.equal(w.label.dataset.zone, 'danger');
        env.setReduced(false);
        env.fx.initExtra(container([later.spark]));
        assert.equal(env.observers.length, 2);
        env.setReduced(true);
        assert.equal(later.line.style.strokeDashoffset, '0');
        assert.ok(env.observers.every(observer => observer.observed.size === 0));
    }
});

test('温度计高度和仪表指针在首帧前更新也始终对应最新数值', () => {
    const w = temperatureWidgets();
    const needle = element();
    const gauge = element('gauge', { value: '12' }, { '.fx-gauge-needle': needle });
    const env = page([w.vertical, gauge]);
    env.intersect(w.vertical);
    env.intersect(gauge);
    env.fx.update(w.vertical, 40);
    env.fx.update(gauge, 88);
    const angle = needle.style.transform;
    assert.equal(w.mercury.style.height, '126px');
    env.frame(16);
    assert.equal(w.mercury.style.height, '126px');
    assert.equal(needle.style.transform, angle);
});

test('新数字动画取代正在运行的旧动画，到原定结束时间也不会回退', () => {
    const w = temperatureWidgets();
    const number = element();
    const counter = element('counter', { value: '12' }, { '.fx-num': number });
    const env = page([counter, w.vertical]);
    env.intersect(counter);
    env.intersect(w.vertical);
    env.frame(200);
    env.fx.update(counter, 88);
    env.fx.update(w.vertical, 40);
    env.frame(1110);
    assert.equal(number.textContent, '88');
    env.frame(1250);
    assert.equal(number.textContent, '88');
    env.frame(1320);
    assert.equal(w.value.textContent, '40.0');
    env.frame(1550);
    assert.equal(w.value.textContent, '40.0');
    assert.equal(env.frames.size, 0);
});

test('开启减少动态效果立即结束活动数字，随后恢复动画也不会写回旧值', () => {
    for (const supportsObserver of [true, false]) {
        const w = temperatureWidgets();
        const number = element();
        const counter = element('counter', { value: '12' }, { '.fx-num': number });
        const env = page([counter, w.vertical], { supportsObserver });
        env.intersect(counter);
        env.intersect(w.vertical);
        env.frame(150);
        env.fx.update(counter, 88);
        env.fx.update(w.vertical, 40);
        env.frame(350);
        assert.ok(Number(number.textContent) < 88 && Number(w.value.textContent) < 40);
        env.setReduced(true);
        assert.equal(number.textContent, '88');
        assert.equal(w.value.textContent, '40.0');
        assert.equal(env.frames.size, 0);
        env.setReduced(false);
        env.finishAnimations();
        assert.equal(number.textContent, '88');
        assert.equal(w.value.textContent, '40.0');
    }
});

test('进入视口后在第一帧前开启减少动态效果，温度立即落在最终位置', () => {
    const w = temperatureWidgets();
    const env = page([w.horizontal, w.vertical]);
    env.intersect(w.horizontal);
    env.intersect(w.vertical);
    env.setReduced(true);
    assert.equal(w.mercury.style.height, '91px');
    assert.equal(w.value.textContent, '27.5');
    assert.ok(Math.abs(parseFloat(w.marker.style.left) - 100 / 9) < 0.0001);
    assert.equal(env.frames.size, 0);
});

function linkedGauge() {
    const low = element(), high = element();
    const gauge = element('gauge', { value: '12' }, { '[data-arc="low"]': low, '[data-arc="high"]': high });
    gauge.id = 'risk';
    const tag = element(undefined, { fxGaugeTag: gauge.id });
    tag.innerHTML = '<span class="fx-level-tag low">低风险</span>';
    const span = element();
    tag.querySelector = selector => {
        if (selector === '.fx-level-tag') return span;
        return selector === '.fx-level-jump' && tag.innerHTML.includes('fx-level-jump') ? span : null;
    };
    return { gauge, tag, low, high };
}

test('减弱动效后更新低风险，旧的等级标签和弧线定时器不会写回高风险', () => {
    const { gauge, tag, low, high } = linkedGauge();
    const env = page([gauge, tag], { files: [scripts[0]] });
    env.intersect(gauge);
    env.fx.update(gauge, 88);
    assert.match(tag.innerHTML, /fx-to-tag fx-level-tag high/);
    env.runTimers(100);
    env.setReduced(true);
    env.fx.update(gauge, 15);
    assert.match(tag.innerHTML, /fx-level-tag low">低风险/);
    env.setReduced(false);
    env.runTimers(2500);
    assert.match(tag.innerHTML, /fx-level-tag low">低风险/);
    assert.equal(low.classList.contains('fx-active'), false);
    assert.equal(high.classList.contains('fx-active'), false);
    assert.equal(env.timers.size, 0);
});

test('普通模式连续更新时，只保留最新等级及相应脉冲', () => {
    const { gauge, tag, low, high } = linkedGauge();
    const env = page([gauge, tag], { files: [scripts[0]] });
    env.intersect(gauge);
    env.fx.update(gauge, 88);
    env.runTimers(100);
    env.fx.update(gauge, 90);
    assert.doesNotMatch(tag.innerHTML, /fx-level-jump/);
    assert.match(tag.innerHTML, /fx-level-tag high/);
    env.runTimers(1450);
    assert.equal(low.classList.contains('fx-active'), false);
    assert.equal(high.classList.contains('fx-active'), true);
    env.fx.update(gauge, 10);
    assert.match(tag.innerHTML, /fx-to-tag fx-level-tag low/);
    env.setReduced(true);
    assert.doesNotMatch(tag.innerHTML, /fx-level-jump/);
    assert.match(tag.innerHTML, /fx-level-tag low">低风险/);
    assert.equal(env.timers.size, 0);

    env.setReduced(false);
    env.fx.update(gauge, 90);
    env.runTimers(3849);
    assert.match(tag.innerHTML, /fx-to-tag fx-level-tag high/);
    env.runTimers(3850);
    assert.doesNotMatch(tag.innerHTML, /fx-level-jump/);
    assert.match(tag.innerHTML, /fx-level-tag high/);
    env.runTimers(6000);
    assert.equal(high.classList.contains('fx-active'), false);
    assert.equal(env.timers.size, 0);
});

test('旧计数差值和对比条定时器不会隐藏新徽章或重新淡出残影', () => {
    const number = element(), delta = element(), fill = element(), hint = element(), ghost = element();
    const counter = element('counter', { value: '10' }, { '.fx-num': number, '.fx-delta': delta });
    const bar = element('bar-compare', { value: '10' }, {
        '.fx-bar-fill': fill, '.fx-bar-hint': hint, '.fx-bar-ghost': ghost,
    });
    const env = page([counter, bar], { files: [scripts[0]] });
    env.intersect(counter);
    env.intersect(bar);
    env.fx.update(counter, 20);
    env.fx.update(bar, 20);
    env.runTimers(100);
    env.setReduced(true);
    env.fx.update(counter, 35);
    env.fx.update(bar, 35);
    env.runTimers(3000);
    assert.equal(delta.textContent, '↑ +15');
    assert.equal(delta.classList.contains('show'), true);
    assert.equal(hint.textContent, '+15');
    assert.equal(hint.classList.contains('show'), true);
    assert.equal(ghost.classList.contains('fading'), false);
    assert.equal(env.timers.size, 0);
});

test('两个旧脚本可以独立使用，基础三个组件保留更新选项', () => {
    const number = element(), delta = element(), fill = element(), gaugeNumber = element();
    const counter = element('counter', { value: '2.9', decimals: '1' }, { '.fx-num': number, '.fx-delta': delta });
    const bar = element('bar-compare', { value: '10' }, { '.fx-bar-fill': fill });
    const gauge = element('gauge', { value: '33' }, { '.fx-gauge-value': gaugeNumber });
    const core = page([counter, bar, gauge], { reduced: true, files: [scripts[0]] });
    assert.equal(core.fx.rebind, core.fx.initAll);
    assert.equal(number.textContent, '2.9');
    assert.equal(fill.style.width, '10%');
    assert.equal(gaugeNumber.textContent, '33');
    core.fx.update(counter, 7.3, { unit: '项', invertColor: true });
    core.fx.update(bar, 70, { level: 'high' });
    core.fx.update(gauge, 52);
    assert.equal(delta.textContent, '↑ +4.4项');
    assert.equal(delta.classList.contains('down'), true);
    assert.equal(fill.dataset.level, 'high');
    assert.equal(gaugeNumber.textContent, '52');

    const item = element();
    const trendLine = element();
    trendLine.getTotalLength = () => 125;
    const trend = element('trend-line', { values: '[{"label":"A","score":40}]' }, { '.fx-trend-line': trendLine });
    const shap = element('shap-bar', { features: '[{"name":"A","value":2}]' });
    const alerts = element('alert-list', {}, { '.fx-alert-item, [data-alert-item]': [item] });
    const radar = element('radar', { axes: '["A","B","C"]', values: '[2,4,5]' });
    const { horizontal, tip } = temperatureWidgets();
    const extra = page([trend, shap, alerts, radar, horizontal], { reduced: true, files: [scripts[1]] });
    assert.match(trend.innerHTML, /fx-trend-line/);
    assert.equal(trendLine.style.strokeDashoffset, '0');
    assert.match(shap.innerHTML, /fx-shap-bar pos/);
    assert.match(radar.innerHTML, /fx-radar-shape/);
    assert.equal(item.style.animationDelay, '0ms');
    extra.fx.update(horizontal, -10);
    assert.equal(tip.textContent, '-10°C');
});

test('局部重绑保留两个入口的作用范围，无观察器时直接绑定', () => {
    const env = page([], { supportsObserver: false, loading: false });
    const num = element();
    const counter = element('counter', { value: '5' }, { '.fx-num': num });
    const { horizontal, tip } = temperatureWidgets();
    const root = container([counter, horizontal]);
    env.fx.rebind(root);
    env.fx.update(horizontal, 32);
    assert.equal(tip.textContent, '');
    env.fx.initExtra(root);
    env.finishAnimations();
    assert.equal(num.textContent, '5');
    assert.equal(tip.textContent, '0°C');
    env.fx.update(horizontal, 32);
    assert.equal(tip.textContent, '32°C');
});

test('混合组件保留各自的入场阈值，追加组件继续使用已有观察器', () => {
    const counter = element('counter', {}, { '.fx-num': element() });
    const { horizontal, spark } = temperatureWidgets();
    const env = page([counter, horizontal]);
    env.fx.initExtra(container([spark]));
    assert.deepEqual(env.observers.map(observer => [observer.threshold, [...observer.observed]]),
        [[0.15, [counter]], [0.1, [horizontal, spark]]]);
});

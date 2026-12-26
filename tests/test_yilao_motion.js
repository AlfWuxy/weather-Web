/* 用合成页面和可控的视口、焦点、动画帧验证真实动效入口。 */
'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = readFileSync(path.join(__dirname, '../static/js/yilao-motion.js'), 'utf8');

function page({ reduced = false, supportsObserver = true, legacyMedia = false, search = '' } = {}) {
    const additions = [];
    function element(attributes = {}, text = '') {
        const classes = new Set((attributes.class || '').split(/\s+/).filter(Boolean));
        const listeners = new Map();
        const node = {
            children: [],
            dataset: Object.fromEntries(Object.entries(attributes)
                .filter(([key]) => key.startsWith('data-'))
                .map(([key, value]) => [key.slice(5), value])),
            style: {},
            rect: { top: 0, bottom: 100, left: 0, right: 300 },
            classList: {
                add: (...names) => names.forEach(name => {
                    classes.add(name);
                    additions.push({ element: node, name });
                }),
                contains: name => classes.has(name),
            },
            set className(value) {
                classes.clear();
                value.split(/\s+/).forEach(name => classes.add(name));
            },
            get textContent() { return text + this.children.map(child => child.textContent).join(''); },
            set textContent(value) { text = String(value); this.children = []; },
            appendChild(child) {
                child.parentElement = this;
                this.children.push(child);
                return child;
            },
            getAttribute: key => attributes[key] ?? null,
            setAttribute(key, value) { attributes[key] = String(value); },
            matches(selector) {
                return selector.split(',').some(part => {
                    const match = part.trim().match(/^(?:\.([\w-]+))?(?:\[([\w-]+)\])?$/);
                    return match && (!match[1] || classes.has(match[1]))
                        && (!match[2] || Object.hasOwn(attributes, match[2]));
                });
            },
            getBoundingClientRect() { return this.rect; },
            addEventListener(name, handler) { listeners.set(name, handler); },
            focusIn(target) { listeners.get('focusin')?.({ target }); },
        };
        return node;
    }

    const body = element();
    function descendants(parent) {
        return parent.children.flatMap(child => [child, ...descendants(child)]);
    }
    const document = {
        body, activeElement: body, readyState: 'complete',
        documentElement: { clientWidth: 1200, clientHeight: 800 },
        querySelectorAll: selector => descendants(body).filter(el => el.matches(selector)),
        createElement: () => element(), createTextNode: text => element({}, text),
    };
    const observers = [];
    class Observer {
        constructor(callback) { this.callback = callback; this.observed = new Set(); observers.push(this); }
        observe(el) { this.observed.add(el); }
        unobserve(el) { this.observed.delete(el); }
        disconnect() { this.observed.clear(); }
        intersect(el) { this.callback([{ target: el, isIntersecting: true }]); }
    }
    const mediaListeners = [];
    const media = {
        matches: reduced,
        set(value) { this.matches = value; mediaListeners.forEach(fn => fn({ matches: value })); },
    };
    if (legacyMedia) media.addListener = fn => mediaListeners.push(fn);
    else media.addEventListener = (event, fn) => { assert.equal(event, 'change'); mediaListeners.push(fn); };

    const frames = new Map();
    let frameId = 0;
    let time = 0;
    const storage = new Map();
    const window = {
        location: { search },
        localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
        innerWidth: 1200, innerHeight: 800, matchMedia: () => media,
        requestAnimationFrame(fn) { frames.set(++frameId, fn); return frameId; },
        cancelAnimationFrame(id) { frames.delete(id); },
    };
    if (supportsObserver) window.IntersectionObserver = Observer;
    return {
        element, body, document, window, media, frames, additions, storage,
        run() {
            vm.runInNewContext(script, {
                window, document, URLSearchParams, IntersectionObserver: Observer, performance: { now: () => time },
            });
        },
        observing: el => observers.some(observer => observer.observed.has(el)),
        intersect(el) { observers.filter(o => o.observed.has(el)).forEach(o => o.intersect(el)); },
        frame(at) {
            time = at;
            const pending = [...frames.values()];
            frames.clear();
            pending.forEach(fn => fn(at));
        },
    };
}

function below(el) {
    el.rect = { top: 1100, bottom: 1250, left: 0, right: 100 };
    return el;
}

test('首屏先显示，视口外内容在进入视口时展开一次', () => {
    const env = page();
    const visible = env.body.appendChild(env.element({ class: 'yl-section' }));
    const later = env.body.appendChild(below(env.element({ class: 'narrative-step' })));
    env.run();
    const shown = env.additions.findIndex(item => item.element === visible && item.name === 'in-view');
    const ready = env.additions.findIndex(item => item.element === env.body && item.name === 'motion-ready');
    assert.ok(shown >= 0 && shown < ready);
    assert.equal(env.observing(visible), false);
    assert.equal(later.classList.contains('in-view'), false);
    assert.equal(env.observing(later), true);
    env.intersect(later);
    assert.equal(later.classList.contains('in-view'), true);
    assert.equal(env.observing(later), false);
});

test('初始化已有焦点以及稍后键盘移入都展开所有入场祖先', () => {
    for (const initiallyFocused of [true, false]) {
        const env = page();
        const outer = env.body.appendChild(below(env.element({ class: 'yl-section' })));
        const inner = outer.appendChild(below(env.element({ 'data-animate-in': '' })));
        const link = inner.appendChild(env.element({ href: '#forecast' }, '看看预报'));
        if (initiallyFocused) env.document.activeElement = link;
        env.run();
        if (!initiallyFocused) env.body.focusIn(link);
        assert.equal(outer.classList.contains('in-view'), true);
        assert.equal(inner.classList.contains('in-view'), true);
        assert.equal(env.observing(inner), false);
        assert.equal(env.observing(outer), false);
    }
});

test('标题整体入场，保留原文、强调和链接节点', () => {
    const env = page();
    const title = env.body.appendChild(env.element({ 'data-words': '' }, '天气提醒'));
    const emphasis = title.appendChild(env.element({}, '今天'));
    const link = title.appendChild(env.element({ href: '#forecast' }, '查看预报'));
    env.run();
    assert.equal(title.textContent, '天气提醒今天查看预报');
    assert.equal(title.children.length, 2);
    assert.equal(title.children[0], emphasis);
    assert.equal(title.children[1], link);
    assert.equal(title.classList.contains('yl-fade-up'), true);
    assert.equal(title.classList.contains('in-view'), true);
});

test('初始减少动态效果或缺少观察器时，区块和数字直接显示', () => {
    for (const options of [{ reduced: true }, { supportsObserver: false }]) {
        const env = page(options);
        const section = env.body.appendChild(below(env.element({ class: 'yl-section' })));
        const counter = section.appendChild(env.element({ class: 'yl-count', 'data-target': '27.5', 'data-decimals': '1' }));
        env.run();
        assert.equal(section.classList.contains('in-view'), true);
        assert.equal(counter.textContent, '27.5');
        assert.equal(env.observing(section), false);
        assert.equal(env.observing(counter), false);
    }
});

test('开启减少动态效果立即展开剩余内容，结束已开始和仍在等待的数字滚动', () => {
    for (const legacyMedia of [false, true]) {
        const env = page({ legacyMedia });
        const section = env.body.appendChild(below(env.element({ class: 'yl-section' })));
        const started = env.body.appendChild(env.element({ class: 'yl-count', 'data-target': '27.5', 'data-decimals': '1' }));
        const waiting = section.appendChild(env.element({ class: 'yl-count', 'data-target': '16' }));
        env.run();
        env.intersect(started);
        env.frame(100);
        assert.ok(Number(started.textContent) > 0 && Number(started.textContent) < 27.5);
        env.media.set(true);
        assert.equal(section.classList.contains('in-view'), true);
        assert.equal(started.textContent, '27.5');
        assert.equal(waiting.textContent, '16');
        assert.equal(env.observing(section), false);
        assert.equal(env.observing(waiting), false);
        env.media.set(false);
        env.frame(200);
        assert.equal(started.textContent, '27.5');
        assert.equal(env.frames.size, 0);
        assert.equal(section.classList.contains('in-view'), true);
    }
});

test('正常数字滚动按精度结束，保留无效值的原有占位', () => {
    const env = page();
    const count = env.body.appendChild(env.element({ class: 'yl-count', 'data-target': '-2.75', 'data-decimals': '2' }));
    const missing = env.body.appendChild(env.element({ class: 'yl-count', 'data-target': '无数据' }, '—'));
    const empty = env.body.appendChild(env.element({ class: 'yl-count', 'data-target': '' }, '—'));
    env.run();
    env.intersect(count);
    env.frame(900);
    assert.equal(count.textContent, '-2.75');
    assert.equal(missing.textContent, '—');
    assert.equal(env.observing(empty), false);
    assert.equal(empty.textContent, '—');
    assert.equal(env.frames.size, 0);
});

test('沿用链接和本地设置中的动效组合，预览切换仍可保存', () => {
    const env = page({ search: '?motion=m4%20m4%20m7' });
    env.storage.set('motion', 'm3');
    env.run();
    assert.equal(env.body.getAttribute('data-motion'), 'm4');
    env.window.setMotion('m2 m5');
    assert.equal(env.body.getAttribute('data-motion'), 'm2 m5');
    assert.equal(env.storage.get('motion'), 'm2 m5');
});

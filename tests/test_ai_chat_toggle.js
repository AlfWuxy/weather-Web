const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const sharedScript = readFileSync(path.join(__dirname, '../static/js/ai-floating-chat.js'), 'utf8');
const questionPage = readFileSync(path.join(__dirname, '../templates/ai_question.html'), 'utf8');

function setup({ width = 1280, question = true, authenticated = true } = {}) {
    function element(parent) {
        const classes = new Set();
        return {
            parent, listeners: {}, attributes: {}, dataset: {}, style: {},
            classList: {
                contains: name => classes.has(name),
                toggle: (name, active) => active ? classes.add(name) : classes.delete(name)
            },
            addEventListener(type, listener) { (this.listeners[type] ??= []).push(listener); },
            setAttribute(name, value) {
                this.attributes[name] = value;
                if (name === 'disabled') this.disabled = true;
            },
            contains(node) {
                for (let current = node; current; current = current.parent) {
                    if (current === this) return true;
                }
                return false;
            },
            focus() { document.activeElement = this; }
        };
    }
    const document = element();
    document.body = element(document);
    document.activeElement = document.body;
    const root = element(document.body);
    root.dataset.authenticated = authenticated ? '1' : '0';
    const opener = question ? element(document.body) : null;
    const icon = opener && element(opener);
    document.getElementById = id => ({ 'ai-floating-chat': root, openAiChat: opener })[id];
    const parts = {};
    root.querySelector = selector => (parts[selector] ??= element(root));
    const writes = [];
    const localStorage = {
        getItem: () => null, removeItem() {},
        setItem(key, value) { if (key === 'ai_chat_open') writes.push(JSON.parse(value)); }
    };
    let pendingFocus;
    const window = {
        matchMedia: query => ({ matches: query === '(max-width: 767.98px)' && width < 768 }),
        addEventListener() {},
        setTimeout(callback) { pendingFocus = callback; return 1; },
        clearTimeout() { pendingFocus = null; },
        requestAnimationFrame(callback) { callback(); }
    };
    const context = vm.createContext({ window, document, localStorage });
    vm.runInContext(sharedScript, context);
    if (question) {
        assert.match(questionPage, /<button\b[^>]*\bid="openAiChat"/);
        for (const [, script] of questionPage.matchAll(/<script>([\s\S]*?)<\/script>/g)) {
            vm.runInContext(script, context);
        }
    }
    // 从实际命中的子元素开始冒泡，同一事件会抵达 document。
    function fire(type, target, details = {}) {
        const event = { type, target, ...details, preventDefault() { this.defaultPrevented = true; } };
        for (let current = target; current; current = current.parent) {
            for (const listener of current.listeners[type] || []) listener(event);
        }
        pendingFocus?.();
        pendingFocus = null;
        return event;
    }
    return {
        document, opener, icon, outside: element(document.body), parts, writes, fire,
        api: window.AIChat, reloadScript: () => vm.runInContext(sharedScript, context)
    };
}

test('桌面点击独立页按钮中的图标只打开一次，Escape 将焦点还给该按钮', () => {
    const { document, opener, icon, outside, parts, writes, fire } = setup();
    outside.focus();
    fire('click', icon);
    assert.deepEqual(writes, [1]);
    assert.equal(parts['.ai-chat-window'].attributes['aria-hidden'], 'false');
    const input = parts['#ai-chat-input'];
    assert.equal(document.activeElement, input);
    assert.equal(fire('keydown', input, { key: 'Escape' }).defaultPrevented, true);
    assert.deepEqual(writes, [1, 0]);
    assert.equal(parts['.ai-chat-toggle'].attributes['aria-expanded'], 'false');
    assert.equal(document.activeElement, opener);
});

test('原生按钮 Enter 打开，点击窗内保持打开，点击桌面其他控件关闭并保留其焦点', () => {
    const { document, opener, outside, parts, writes, fire } = setup();
    let clicks = 0;
    document.addEventListener('click', () => { clicks++; });
    opener.focus();
    // 原生按钮在未拦截 Enter 时发出 detail 为 0 的 click。
    assert.ok(!fire('keydown', opener, { key: 'Enter' }).defaultPrevented);
    fire('click', opener, { detail: 0 });
    fire('click', parts['#ai-chat-input']);
    assert.deepEqual(writes, [1]);
    outside.focus();
    fire('click', outside);
    assert.deepEqual(writes, [1, 0]);
    assert.equal(document.activeElement, outside);
    assert.equal(clicks, 3);
});

test('390px 独立页打开后点击外部保持展开，关闭按钮返回原入口', () => {
    const { document, opener, outside, parts, writes, fire } = setup({ width: 390 });
    fire('click', opener);
    fire('click', outside);
    assert.deepEqual(writes, [1]);
    fire('click', parts['.ai-chat-close']);
    assert.deepEqual(writes, [1, 0]);
    assert.equal(document.activeElement, opener);
});

test('其他页的浮动入口和公开开关继续工作，未登录时聚焦关闭按钮', () => {
    const { document, parts, outside, writes, fire, api } = setup({ question: false, authenticated: false });
    const toggle = parts['.ai-chat-toggle'];
    const close = parts['.ai-chat-close'];
    fire('click', toggle);
    assert.equal(document.activeElement, close);
    fire('click', close);
    assert.equal(document.activeElement, toggle);
    outside.focus();
    api.open();
    api.close();
    assert.deepEqual(writes, [1, 0, 1, 0]);
    assert.equal(document.activeElement, outside);
});

test('同一浮窗重复加载脚本后，各按钮仍只处理一次点击', () => {
    const { document, opener, parts, writes, fire, reloadScript } = setup();
    reloadScript();
    fire('click', parts['.ai-chat-toggle']);
    assert.deepEqual(writes, [1]);
    assert.equal(document.activeElement, parts['#ai-chat-input']);
    fire('click', parts['.ai-chat-close']);
    fire('click', opener);
    fire('keydown', parts['#ai-chat-input'], { key: 'Escape' });
    assert.deepEqual(writes, [1, 0, 1, 0]);
    assert.equal(document.activeElement, opener);
});

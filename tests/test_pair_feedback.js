const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const template = fs.readFileSync(path.join(root, 'templates/pair_management.html'), 'utf8');

function element() {
    const attributes = new Map();
    const classes = new Set();
    return {
        dataset: {}, value: '', textContent: '', children: [], listeners: {},
        classList: {add: name => classes.add(name), remove: name => classes.delete(name), contains: name => classes.has(name)},
        setAttribute(name, value) { attributes.set(name, String(value)); },
        getAttribute(name) { return attributes.get(name) ?? null; },
        removeAttribute(name) { attributes.delete(name); },
        addEventListener(name, callback) { this.listeners[name] = callback; },
        click() { return this.listeners.click(); },
        appendChild(child) { this.children.push(child); },
        replaceChildren(...children) { this.children = children; },
        focus() { this.focused = true; },
        select() { this.selected = true; }
    };
}

function deferred() {
    let resolve;
    const promise = new Promise(done => { resolve = done; });
    return {promise, resolve};
}

const accepted = () => ({ok: true, json: async () => ({success: true})});

function setup({request = async () => accepted(), token = 'synthetic', stored = '[]', copy = async () => true, write = () => {}} = {}) {
    const calls = [], copied = [], timers = new Map();
    let nextTimer = 0;
    const ids = new Map();
    for (const id of ['pairWorkbench', 'reminder-17', 'altContactName', 'altContactPhone', 'altContactList', 'altContactStatus', 'addAltContact']) ids.set(id, element());
    const source = element();
    source.value = '合成第一行\n保留字面量 \\n 与第二行';
    const details = ids.get('reminder-17');
    details.querySelector = () => source;
    const makeButton = (cls, label, kind) => {
        const button = element();
        button.classList.add(cls);
        button.textContent = button.innerHTML = label;
        button.dataset = {pairId: '17', memberId: '22', alertKind: '', kind, message: source.value};
        button.setAttribute('aria-controls', 'reminder-17');
        button.status = element();
        const statusId = 'pair-17-' + (kind || 'copy') + '-status';
        button.setAttribute('aria-describedby', statusId);
        ids.set(statusId, button.status);
        return button;
    };
    const copyButton = makeButton('copy-reminder', '复制行动链接说明');
    const feedback = makeButton('feedback-btn', '我已提醒', 'reminded');
    const acted = makeButton('feedback-btn', '已采取行动', 'acted');
    const page = ids.get('pairWorkbench');
    page.dataset.eventsUrl = '/api/v1/events';
    const document = element();
    document.createElement = () => element();
    document.getElementById = id => ids.get(id);
    document.querySelector = () => token ? {getAttribute: () => token} : null;
    document.querySelectorAll = page.querySelectorAll = selector => {
        if (selector === '.countdown') return [];
        const buttons = [];
        if (selector.includes('.copy-reminder')) buttons.push(copyButton);
        if (selector.includes('.feedback-btn')) buttons.push(feedback, acted);
        return buttons;
    };
    const window = {
        CWClipboard: {copyText(value) { copied.push(value); return copy(); }},
        setTimeout(callback, delay) { timers.set(++nextTimer, {callback, delay}); return nextTimer; },
        clearTimeout(id) { timers.delete(id); }
    };
    const context = {
        document, window, AbortController, setTimeout: window.setTimeout, clearTimeout: window.clearTimeout, setInterval() {}, alert() {},
        localStorage: {getItem() { if (stored instanceof Error) throw stored; return stored; }, setItem: write},
        fetch(url, options) { calls.push({url, payload: JSON.parse(options.body), headers: {...options.headers}}); return request(); }
    };
    for (const [, attributes, inline] of template.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)) {
        const asset = attributes.match(/filename='(js\/[^']+)'/);
        vm.runInNewContext(asset ? fs.readFileSync(path.join(root, 'static', asset[1]), 'utf8') : inline, context);
    }
    document.listeners.DOMContentLoaded?.();
    function fireTimer(predicate) {
        const [id, entry] = Array.from(timers).find(([, timer]) => predicate(timer.delay));
        timers.delete(id);
        entry.callback();
    }
    return {feedback, acted, copyButton, source, details, ids, calls, copied, fireTimer};
}

test('同一动作连续触发只发一次请求，沿用 v1 的身份与字段', async () => {
    const slow = deferred();
    const page = setup({request: () => slow.promise});
    const first = page.feedback.click();
    const second = page.feedback.click();
    assert.equal(page.calls.length, 1);
    assert.equal(page.feedback.getAttribute('aria-disabled'), 'true');
    assert.deepEqual(page.calls[0], {url: '/api/v1/events', payload: {event_type: 'feedback_submitted', source: 'web', pair_id: 17, member_id: 22, meta: {kind: 'reminded'}}, headers: {'Content-Type': 'application/json', 'X-CSRF-Token': 'synthetic'}});
    slow.resolve(accepted());
    await Promise.all([first, second]);
    assert.match(page.feedback.status.textContent, /已提交/);
    assert.equal(page.feedback.getAttribute('aria-disabled'), 'true');
    assert.equal(page.acted.getAttribute('aria-disabled'), null);
});

for (const [scenario, options] of Object.entries({
    '缺少页面凭据': {token: ''}, '网络断开': {request: async () => { throw new Error(); }},
    'HTTP 500': {request: async () => ({ok: false})}, '业务拒绝': {request: async () => ({ok: true, json: async () => ({success: false})})},
    '登录跳转换成 HTML': {request: async () => ({ok: true, json: async () => { throw new SyntaxError(); }})}
})) {
    test(scenario + '时保留原动作并允许重试', async () => {
        const page = setup(options);
        await page.acted.click();
        assert.match(page.acted.status.textContent, /重试/);
        assert.doesNotMatch(page.acted.status.textContent, /已记录|已提交/);
        assert.equal(page.acted.getAttribute('aria-disabled'), null);
        assert.equal(page.acted.textContent, '已采取行动');
        assert.equal(page.calls.length, options.token === '' ? 0 : 1);
    });
}

test('超时后允许重试，前一次迟到的成功不能盖过本次失败', async () => {
    const first = deferred();
    let attempt = 0;
    const page = setup({request: () => ++attempt === 1 ? first.promise : Promise.resolve({ok: false})});
    const pending = page.feedback.click();
    page.fireTimer(delay => delay > 1200);
    await pending;
    await page.feedback.click();
    first.resolve(accepted());
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(page.calls.length, 2);
    assert.match(page.feedback.status.textContent, /重试/);
    assert.equal(page.feedback.getAttribute('aria-disabled'), null);
});

test('无天气时复制完整原文，埋点再慢也不改变反馈或原按钮名', async () => {
    const slow = deferred();
    const page = setup({request: () => slow.promise});
    const click = page.copyButton.click();
    const repeat = page.copyButton.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.copied, [page.source.value]);
    assert.equal(page.calls.length, 1);
    assert.equal(page.calls[0].payload.event_type, 'template_copy');
    assert.deepEqual(page.calls[0].payload.meta, {alert_kind: ''});
    assert.match(page.copyButton.status.textContent, /已复制/);
    page.fireTimer(delay => delay === 1200);
    slow.resolve({ok: false});
    await Promise.all([click, repeat]);
    assert.equal(page.copyButton.textContent, '复制行动链接说明');
    assert.equal(page.copyButton.status.textContent, '');
});

test('剪贴板不可用时展开该卡片的原文，给键盘焦点和选择区域', async () => {
    const page = setup({copy: async () => false});
    await page.copyButton.click();
    assert.equal(page.details.open, true);
    assert.equal(page.source.focused, true);
    assert.equal(page.source.selected, true);
    assert.equal(page.calls.length, 0);
    assert.equal(page.copyButton.getAttribute('aria-disabled'), null);
    assert.match(page.copyButton.status.textContent, /手动复制/);
    assert.match(template, /<textarea\b[^>]*readonly[^>]*>\{\{\s*item\.reminder_message\s*\}\}<\/textarea>/);
});

test('损坏或不可访问的本机联系人不阻断复制和反馈，也不覆盖原存储', async () => {
    for (const stored of ['{', '{}', '[null]', new Error('不可读取')]) {
        const page = setup({stored, write: () => assert.fail('不能覆盖无法解析的联系人')});
        assert.match(page.ids.get('altContactStatus').textContent, /读取/);
        await page.acted.click();
        await page.copyButton.click();
        assert.match(page.acted.status.textContent, /已提交/);
        assert.match(page.copyButton.status.textContent, /已复制/);
    }
});

test('旧联系人可读取，保存失败时保留输入和原列表供重试', () => {
    const writes = [];
    let blocked = true;
    const page = setup({stored: '[{"name":"示例甲","phone":""}]', write(key, value) {
        if (blocked) throw new Error('不可写入');
        writes.push([key, JSON.parse(value)]);
    }});
    const name = page.ids.get('altContactName');
    const list = page.ids.get('altContactList');
    const add = page.ids.get('addAltContact');
    assert.equal(list.children[0].children[0].children[0].textContent, '示例甲');
    name.value = '示例乙';
    add.click();
    assert.equal(name.value, '示例乙');
    assert.equal(list.children.length, 1);
    assert.match(page.ids.get('altContactStatus').textContent, /未保存/);
    blocked = false;
    add.click();
    assert.equal(name.value, '');
    assert.equal(list.children.length, 2);
    list.children[0].children[1].click();
    assert.deepEqual(writes.at(-1), ['heat_action_alt_contacts', [{name: '示例乙', phone: ''}]]);
    assert.equal(page.calls.length, 0);
});

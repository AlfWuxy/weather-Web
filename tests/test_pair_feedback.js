const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const template = fs.readFileSync(path.join(root, 'templates/pair_management.html'), 'utf8');
const actionTemplate = fs.readFileSync(path.join(root, 'templates/action_checkin.html'), 'utf8');
const singleKey = 'heat_action_contact';
const listKey = 'heat_action_alt_contacts';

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
        click() { if (!this.disabled) return this.listeners.click?.(); },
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

function contactStorage(values = {}) {
    return {
        data: new Map(Object.entries(values)), reads: [], writes: [],
        getItem(key) {
            this.reads.push(key);
            if (this.blockRead) throw new Error('合成存储错误详情');
            return this.data.get(key) ?? null;
        },
        setItem(key, value) {
            this.writes.push(key);
            if (this.blockWrite) throw new Error('合成存储错误详情');
            this.data.set(key, value);
        }
    };
}

function runScripts(markup, context) {
    const ready = [];
    context.document.addEventListener = (event, callback) => {
        if (event === 'DOMContentLoaded') ready.push(callback);
    };
    for (const [, attributes, inline] of markup.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)) {
        const asset = attributes.match(/filename='(js\/[^']+)'/);
        vm.runInNewContext(asset ? fs.readFileSync(path.join(root, 'static', asset[1]), 'utf8') : inline, context);
    }
    for (const callback of ready) callback();
}

function readContactMarkup(markup, ids, buttonId, statusId) {
    const buttonTag = markup.match(new RegExp('<button\\b([^>]*\\bid="' + buttonId + '"[^>]*)>'))[1];
    const statusText = markup.match(new RegExp('<div\\b[^>]*\\bid="' + statusId + '"[^>]*>([^<]*)</div>'))[1];
    ids.get(buttonId).disabled = /(?:^|\s)disabled(?:[\s=]|$)/.test(buttonTag);
    ids.get(statusId).textContent = statusText.trim();
}

function setupAction({storage = contactStorage(), focus = false, reduced = false, lookup = false, draft = {}, scripts = true} = {}) {
    const ids = new Map();
    const calls = [], scrolls = [];
    if (!lookup) {
        for (const [, id] of actionTemplate.matchAll(/\bid="(localContact\w+|saveLocalContact|debrief-section)"/g)) {
            ids.set(id, element());
        }
        readContactMarkup(actionTemplate, ids, 'saveLocalContact', 'localContactStatus');
        ids.get('localContactName').value = draft.name ?? '';
        ids.get('localContactPhone').value = draft.phone ?? '';
        ids.get('debrief-section').scrollIntoView = options => scrolls.push({...options});
    }
    const markup = actionTemplate.replace(/{%\s*if focus_debrief\s*%}([\s\S]*?){%\s*endif\s*%}/g,
        (_, section) => focus ? section : '');
    if (scripts) runScripts(markup, {
        document: {getElementById: id => ids.get(id), querySelectorAll: () => []},
        window: {matchMedia: query => ({matches: reduced && query === '(prefers-reduced-motion: reduce)'})},
        localStorage: storage, fetch: () => calls.push('fetch'), setTimeout() {}
    });
    return {ids, calls, scrolls};
}

function setup({clock, request = async () => accepted(), token = 'synthetic', storage = contactStorage(), copy = async () => true, scripts = true} = {}) {
    const calls = [], copied = [], timers = new Map();
    let nextTimer = 0;
    const ids = new Map();
    for (const id of ['pairWorkbench', 'reminder-17', 'altContactName', 'altContactPhone', 'altContactList', 'altContactStatus', 'addAltContact']) ids.set(id, element());
    readContactMarkup(template, ids, 'addAltContact', 'altContactStatus');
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
    const copyButton = makeButton('copy-reminder', '复制短码和说明');
    const feedback = makeButton('feedback-btn', '我已提醒', 'reminded');
    const acted = makeButton('feedback-btn', '已采取行动', 'acted');
    const page = ids.get('pairWorkbench');
    page.dataset.eventsUrl = '/api/v1/events';
    const document = element();
    document.createElement = () => element();
    document.getElementById = id => ids.get(id);
    document.querySelector = () => token ? {getAttribute: () => token} : null;
    document.querySelectorAll = page.querySelectorAll = selector => {
        if (selector === '.countdown') return clock ? [clock.counter] : [];
        const buttons = [];
        if (selector.includes('.copy-reminder')) buttons.push(copyButton);
        if (selector.includes('.feedback-btn')) buttons.push(feedback, acted);
        return buttons;
    };
    const window = {
        setInterval(callback) { clock.tick = callback; },
        CWClipboard: {copyText(value) { copied.push(value); return copy(); }},
        setTimeout(callback, delay) { timers.set(++nextTimer, {callback, delay}); return nextTimer; },
        clearTimeout(id) { timers.delete(id); }
    };
    const context = {
        Date: clock ? {now: () => clock.now} : Date,
        document, window, AbortController, setTimeout: window.setTimeout, clearTimeout: window.clearTimeout, setInterval() {}, alert() {},
        localStorage: storage,
        fetch(url, options) { calls.push({url, payload: JSON.parse(options.body), headers: {...options.headers}}); return request(); }
    };
    if (scripts) runScripts(template, context);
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
    assert.equal(page.copyButton.textContent, '复制短码和说明');
    assert.match(page.copyButton.status.textContent, /请到微信里单独发给这位老人/);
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
    assert.match(template, /<textarea\b[^>]*readonly[^>]*>\{\{\s*item\.neutral_message\|default\(item\.reminder_message\)\s*\}\}<\/textarea>/);
});

test('损坏或不可访问的本机联系人不阻断复制和反馈，也不覆盖原存储', async () => {
    const original = '[{"name":"合成保留值"}]';
    for (const stored of ['{', '{}', '[null]', '[{"phone":["合成保留值"]}]', '[{}]', '[{"opaque":7}]',
        '[{"name":"合成保留值"},{"name":"  ","phone":""}]', original]) {
        const storage = contactStorage({[listKey]: stored});
        storage.blockRead = stored === original;
        const page = setup({storage});
        const status = page.ids.get('altContactStatus');
        assert.match(status.textContent, /读取/);
        assert.doesNotMatch(status.textContent, /合成保留值|合成存储错误详情/);
        assert.equal(page.ids.get('altContactList').children.length, 0);
        page.ids.get('altContactName').value = '合成新增';
        page.ids.get('addAltContact').click();
        assert.deepEqual(storage.writes, []);
        assert.equal(storage.data.get(listKey), stored);
        assert.equal(page.calls.length, 0);
        await page.acted.click();
        await page.copyButton.click();
        assert.match(page.acted.status.textContent, /已提交/);
        assert.match(page.copyButton.status.textContent, /已复制/);
    }
});

test('旧联系人可读取，保存失败时保留输入和原列表供重试', () => {
    const original = '[{"name":"示例甲","phone":""}]';
    const storage = contactStorage({[listKey]: original});
    storage.blockWrite = true;
    const page = setup({storage});
    const name = page.ids.get('altContactName');
    const list = page.ids.get('altContactList');
    const add = page.ids.get('addAltContact');
    assert.equal(list.children[0].children[0].children[0].textContent, '示例甲');
    name.value = '示例乙';
    add.click();
    assert.equal(name.value, '示例乙');
    assert.equal(list.children.length, 1);
    assert.match(page.ids.get('altContactStatus').textContent, /未保存/);
    assert.equal(storage.data.get(listKey), original);
    storage.blockWrite = false;
    add.click();
    assert.equal(name.value, '');
    assert.equal(list.children.length, 2);
    const removeFirst = list.children[0].children[1];
    storage.blockWrite = true;
    removeFirst.click();
    assert.equal(list.children.length, 2);
    assert.equal(JSON.parse(storage.data.get(listKey)).length, 2);
    assert.match(page.ids.get('altContactStatus').textContent, /未保存/);
    storage.blockWrite = false;
    removeFirst.click();
    removeFirst.click();
    assert.deepEqual(JSON.parse(storage.data.get(listKey)), [{name: '示例乙', phone: ''}]);
    assert.equal(page.calls.length, 0);
});

test('行动页读取损坏、格式错误或被拒的记录时仍定位复盘且不覆盖原值', () => {
    const original = '{"name":"合成保留值"}';
    for (const stored of ['{"name":"合成保留值"', '', 'null', '[]', '{"phone":["合成保留值"]}', original]) {
        const storage = contactStorage({[singleKey]: stored});
        storage.blockRead = stored === original;
        const page = setupAction({storage, focus: true, reduced: true});
        assert.deepEqual(page.scrolls, [{behavior: 'auto', block: 'start'}]);
        const status = page.ids.get('localContactStatus');
        assert.match(status.textContent, /读取/);
        assert.doesNotMatch(status.textContent, /合成保留值|合成存储错误详情|已保存/);
        assert.equal(page.ids.get('localContactName').value, '');
        assert.equal(page.ids.get('localContactPhone').value, '');
        page.ids.get('localContactName').value = '合成编辑';
        page.ids.get('saveLocalContact').click();
        assert.deepEqual(storage.writes, []);
        assert.equal(storage.data.get(singleKey), stored);
        assert.equal(page.calls.length, 0);
    }
});

test('修复读取权限后重开行动页能编辑旧对象，写失败后保留输入并可重试或清空', () => {
    const original = '{"name":"合成旧名","example":7}';
    const storage = contactStorage({[singleKey]: original});
    storage.blockRead = true;
    setupAction({storage});
    storage.blockRead = false;
    const page = setupAction({storage, focus: true});
    assert.deepEqual(page.scrolls, [{behavior: 'smooth', block: 'start'}]);
    assert.deepEqual(storage.writes, []);
    const name = page.ids.get('localContactName'), phone = page.ids.get('localContactPhone');
    const save = page.ids.get('saveLocalContact'), status = page.ids.get('localContactStatus');
    assert.equal(name.value, '合成旧名');
    assert.equal(phone.value, '');
    phone.value = '合成号码';
    storage.blockWrite = true;
    save.click();
    assert.match(status.textContent, /未保存/);
    assert.doesNotMatch(status.textContent, /已保存|合成存储错误详情|合成号码/);
    assert.doesNotMatch(save.textContent, /已保存/);
    assert.equal(phone.value, '合成号码');
    assert.equal(storage.data.get(singleKey), original);
    storage.blockWrite = false;
    save.click();
    assert.match(status.textContent, /已保存/);
    assert.deepEqual(JSON.parse(storage.data.get(singleKey)), {name: '合成旧名', phone: '合成号码', example: 7});
    phone.value = '合成未存号码';
    phone.listeners.input?.();
    assert.doesNotMatch(status.textContent, /已保存/);
    storage.blockRead = true;
    save.click();
    assert.match(status.textContent, /未保存/);
    assert.equal(phone.value, '合成未存号码');
    assert.equal(JSON.parse(storage.data.get(singleKey)).phone, '合成号码');
    storage.blockRead = false;
    name.value = phone.value = '';
    save.click();
    assert.deepEqual(JSON.parse(storage.data.get(singleKey)), {name: '', phone: '', example: 7});
    assert.equal(page.calls.length, 0);
});

test('两个页面可在同一本机存储独立编辑，已有的对象字段和数组成员均保留', () => {
    const originalList = '[{"phone":"合成列表号码","example":9}]';
    const storage = contactStorage({[listKey]: originalList});
    const action = setupAction({storage});
    assert.deepEqual(action.scrolls, []);
    assert.deepEqual(storage.reads, [singleKey]);
    action.ids.get('localContactName').value = '合成单人';
    action.ids.get('saveLocalContact').click();
    const single = storage.data.get(singleKey);
    assert.deepEqual(JSON.parse(single), {name: '合成单人', phone: ''});
    assert.equal(storage.data.get(listKey), originalList);
    storage.reads.length = 0;
    const pair = setup({storage});
    assert.deepEqual(storage.reads, [listKey]);
    pair.ids.get('altContactName').value = '合成列表成员';
    pair.ids.get('addAltContact').click();
    assert.equal(storage.data.get(singleKey), single);
    assert.deepEqual(JSON.parse(storage.data.get(listKey)), [
        {phone: '合成列表号码', example: 9}, {name: '合成列表成员', phone: ''}
    ]);
    assert.deepEqual(storage.writes, [singleKey, listKey]);
    assert.equal(action.calls.length + pair.calls.length, 0);
});

test('另一页面在编辑期间改了同一键，旧页面的保存和列表删除均保留新内容', () => {
    const storage = contactStorage({[singleKey]: '{"name":"合成甲"}', [listKey]: '[{"name":"合成乙"}]'});
    const action = setupAction({storage}), pair = setup({storage});
    const single = '{"name":"合成新单人"}', list = '[{"name":"合成新成员"}]';
    storage.data.set(singleKey, single);
    storage.data.set(listKey, list);
    action.ids.get('localContactName').value = '合成草稿';
    action.ids.get('saveLocalContact').click();
    pair.ids.get('altContactList').children[0].children[1].click();
    assert.deepEqual(storage.writes, []);
    assert.match(action.ids.get('localContactStatus').textContent, /刷新/);
    assert.match(pair.ids.get('altContactStatus').textContent, /刷新/);
    assert.equal(action.ids.get('localContactName').value, '合成草稿');
    assert.equal(storage.data.get(singleKey), single);
    assert.equal(storage.data.get(listKey), list);
    assert.equal(action.calls.length + pair.calls.length, 0);
});

test('行动短码输入页没有联系人控件，不读取本机联系人', () => {
    const storage = contactStorage();
    const page = setupAction({storage, lookup: true});
    assert.deepEqual(storage.reads, []);
    assert.deepEqual(storage.writes, []);
    assert.deepEqual(page.scrolls, []);
    assert.equal(page.calls.length, 0);
});

test('浏览器恢复或用户先填了一栏时保留整份草稿，显式保存后才替换旧记录', () => {
    const original = '{"name":"合成旧姓名","phone":"合成旧电话"}';
    for (const draft of [{name: '合成新姓名', phone: ''}, {name: '', phone: '合成新电话'}, {name: ' ', phone: ''}]) {
        const storage = contactStorage({[singleKey]: original});
        const page = setupAction({storage, draft});
        assert.equal(page.ids.get('localContactName').value, draft.name);
        assert.equal(page.ids.get('localContactPhone').value, draft.phone);
        assert.equal(storage.data.get(singleKey), original);
        assert.deepEqual(storage.writes, []);
        page.ids.get('saveLocalContact').click();
        assert.deepEqual(JSON.parse(storage.data.get(singleKey)), draft);
        assert.equal(page.calls.length, 0);
    }
});

test('无脚本时两个页面的保存均锁定并有提示，只在成功初始化后启用', () => {
    for (const [load, buttonId, statusId] of [
        [setupAction, 'saveLocalContact', 'localContactStatus'], [setup, 'addAltContact', 'altContactStatus']
    ]) {
        const storage = contactStorage();
        const initial = load({storage, scripts: false});
        assert.equal(initial.ids.get(buttonId).disabled, true);
        assert.match(initial.ids.get(statusId).textContent, /尚未就绪|暂不可用/);
        initial.ids.get(buttonId).click();
        assert.deepEqual(storage.reads, []);
        assert.deepEqual(storage.writes, []);
        assert.equal(initial.calls.length, 0);
        storage.blockRead = true;
        const blocked = load({storage});
        assert.equal(blocked.ids.get(buttonId).disabled, true);
        assert.match(blocked.ids.get(statusId).textContent, /无法读取/);
        storage.blockRead = false;
        const ready = load({storage});
        assert.equal(ready.ids.get(buttonId).disabled, false);
        assert.equal(ready.ids.get(statusId).textContent, '');
    }
});


test('倒计时使用服务端给出的时刻，到点后不顺延到第二天', () => {
    const clock = {now: Date.UTC(2026, 11, 31, 11, 59), counter: element()};
    clock.counter.dataset.deadlineMs = String(clock.now + 60000);
    setup({clock});
    assert.equal(clock.counter.textContent, '离 20:00 还有 0小时1分钟');
    clock.now += 60000;
    clock.tick();
    assert.equal(clock.counter.textContent, '请刷新页面，看看最新记录。');
    clock.now += 5 * 3600000;
    clock.tick();
    assert.equal(clock.counter.textContent, '请刷新页面，看看最新记录。');
});

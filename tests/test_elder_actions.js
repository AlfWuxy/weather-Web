'use strict';
// 只运行本地脚本。假表单和假回执不建立网络连接。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const script = fs.readFileSync(path.join(__dirname, '../static/js/elder_actions.js'), 'utf8');
const ref = 'a'.repeat(32), later = 'b'.repeat(32);
function receipt(id, acknowledged = false) {
    return {
        ok: true, help_ref: id, day: '2026-08-10',
        state: {unknown: false, help_requested: true, help_acknowledged: acknowledged}
    };
}
function reply(body, options = {}) {
    return {
        ok: true, redirected: false,
        headers: {get: () => 'application/json; charset=utf-8'},
        json: async () => body,
        ...options
    };
}
function setup(sequence, privatePage = false) {
    let submit;
    const timers = new Map(), sent = [];
    const button = {disabled: false};
    const form = {
        getAttribute: () => '/action/help',
        addEventListener(key, fn) { if (key === 'submit') submit = fn; },
        querySelector: () => button,
    };
    const classes = new Set();
    const help = {classList: {
        add(...args) { args.forEach(value => classes.add(value)); },
        remove(...args) { args.forEach(value => classes.delete(value)); },
    }, textContent: ''};
    const root = {
        dataset: {stateUrl: '/action/state', shortCode: 'synthetic', careRef: privatePage ? 'private' : ''},
        querySelector: key => key === '.elder-help-form' ? form : null
    };
    const ids = {elderThreeButtons: root, helpWaitNote: help};
    const context = {
        document: {getElementById: id => ids[id]},
        window: {addEventListener() {}},
        AbortController, setTimeout(fn, ms) {timers.set(fn, ms);return fn;},
        clearTimeout(fn) {timers.delete(fn);},
        async fetch(url, options) {
            sent.push({url, options});
            const item = sequence.shift();
            if (item instanceof Error) throw item;
            return item;
        }
    };
    vm.runInNewContext(script, context);
    return {
        button, classes, help, timers, sent,
        click: () => submit({preventDefault() {}}),
        poll: () => {
            const next = [...timers.keys()][0];
            timers.delete(next);
            return next();
        }
    };
}

for (const [name, response] of [
    ['没有响应', new Error('offline')],
    ['HTML 200', reply(receipt(ref), {headers: {get: () => 'text/html'}})],
    ['重定向后返回 200', reply(receipt(ref), {redirected: true})],
    ['未授权', reply(receipt(ref), {ok:false})],
    ['无法解析', reply(null, {json: async () => {throw new Error('parse');}})],
    ['缺回执', reply({})],
    ['记录失败', reply({...receipt(ref), ok: false})],
    ['状态未核实', reply({...receipt(ref), state: {unknown: true, help_requested: true, help_acknowledged: true}})],
    ['不是求助', reply({...receipt(ref), state: {unknown: false, help_requested: false, help_acknowledged: false}})],
    ['没有轮次', reply(receipt(null))],
    ['布尔值被转成字符串', reply(receipt(ref, 'false'))],
]) {
    test(name + '时不得显示求助成功', async () => {
        const x = setup([response]);
        await x.click();
        assert.match(x.help.textContent, /不能确认.*120/);
        assert.doesNotMatch(x.help.textContent, /已记录|已确认收到/);
        assert.equal(x.button.disabled, false);
        assert.equal(x.timers.size, 0);
    });
}

test('请求包含绑定，轮询保留求助日期，不把短码写在查询地址里', async () => {
    for (const personal of [false,true]) {
        const x=setup([reply(receipt(ref)),reply(receipt(ref,true))], personal);
        await x.click();
        assert.match(x.help.textContent, /尚未收到确认/);
        await x.poll();
        assert.ok(x.classes.has('is-acked'));
        assert.equal(x.sent[1].url, '/action/state');
        const p=JSON.parse(x.sent[1].options.body);
        assert.equal(p.help_ref, ref);
        assert.equal(p.day, '2026-08-10');
        assert.equal(p.short_code, personal ? undefined : 'synthetic');
        assert.equal(p.care_ref, personal ? 'private' : undefined);
        assert.deepEqual(x.sent.map(r => r.options.method), ['POST','POST']);
        assert.equal(x.timers.size, 0);
    }
});

test('错轮次确认不能替代当前回复',async()=>{
    const x=setup([reply(receipt(ref)),reply(receipt(later,true))]);
    await x.click();
    await x.poll();
    assert.match(x.help.textContent, /无法核实/);
    assert.ok(!x.classes.has('is-acked'));
});

test('新请求发出后才返回的旧确认不能覆盖新一轮',async()=>{
    let deliver;
    const stale=new Promise(resolve=>{deliver=resolve;});
    const x=setup([reply(receipt(ref)),stale,reply(receipt(later))]);
    await x.click();
    const pending=x.poll();
    await x.click();
    deliver(reply(receipt(ref,true)));
    await pending;
    assert.match(x.help.textContent, /尚未收到确认/);
    assert.ok(!x.classes.has('is-acked'));
});

test('连续提交在收到回执前只送出一次',async()=>{
    const x=setup([reply(receipt(ref)),reply(receipt(later))]);
    await Promise.all([x.click(),x.click()]);
    assert.equal(x.sent.length,1);
    assert.equal(x.timers.size,1);
});


function progress(id, acknowledged, closed) {
    const body = receipt(id, acknowledged);
    body.state.closed = closed;
    return body;
}

test('同一轮先确认收到，后由家属标为处理，最后停止查询', async () => {
    for (const personal of [false, true]) {
        const x = setup([
            reply(progress(ref, false, false)),
            reply(progress(ref, true, false)),
            reply(progress(ref, true, true)),
            reply(progress(later, false, false)),
        ], personal);
        await x.click();
        await x.poll();
        assert.match(x.help.textContent, /已确认收到/);
        assert.doesNotMatch(x.help.textContent, /标为已处理/);
        assert.equal(x.timers.size, 1);
        await x.poll();
        assert.match(x.help.textContent, /标为已处理.*直接打电话.*再次求助/);
        assert.equal(x.timers.size, 0);
        await x.click();
        assert.match(x.help.textContent, /尚未收到确认/);
        assert.doesNotMatch(x.help.textContent, /标为已处理/);
        assert.ok(!x.classes.has('is-acked'));
    }
});

test('日期或轮次改变、结案状态冲突均不能替当前求助报结案', async () => {
    for (const stale of [
        {...progress(ref, true, true), day:'2026-08-11'},
        {...progress(ref, true, true), day:'2026-06-31'},
        progress(later, true, true),
        progress(ref, false, true),
        progress(ref, true, 'false'),
        progress(ref, true, 1),
    ]) {
        const x = setup([reply(progress(ref, true, false)), reply(stale)]);
        await x.click();
        await x.poll();
        assert.match(x.help.textContent, /无法核实/);
        assert.doesNotMatch(x.help.textContent, /标为已处理/);
        assert.equal(x.timers.size, 0);
    }
});

test('收到确认后核对次数有界，不推断实际到场或结案', async () => {
    const x = setup(Array.from({length:7}, () => reply(progress(ref, true, false))));
    await x.click();
    for (let i=0; i<6; i++) await x.poll();
    assert.equal(x.sent.length, 7);
    assert.equal(x.timers.size, 0);
    assert.match(x.help.textContent, /已确认收到/);
    assert.doesNotMatch(x.help.textContent, /已到场|标为已处理/);
});

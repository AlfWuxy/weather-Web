// 用页面自身的打印处理器核对打印前后显示的内容。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('宣传材料打印前逐份核对时效，过期时移除原天气，打印后清空副本', () => {
    const html = fs.readFileSync(path.join(__dirname, '../templates/community_announce.html'), 'utf8');
    const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
    const listeners = {};
    const sources = ['Elder', 'Caregiver', 'Community'].map((id, index) => ({
        id, value: '原天气\n第二行',
        checkReminder() { if (index !== 1) this.value = '联系说明'; },
    }));
    const outputs = Object.fromEntries(sources.map(({id}) => [id + '-print', {textContent: ''}]));
    const window = {
        addEventListener(event, cb) { listeners[event] = cb; },
        print() { listeners.beforeprint(); },
    };
    const document = {
        addEventListener(event, cb) { listeners[event] = cb; },
        getElementById(id) { return id === 'printAnnounce' ? window : outputs[id]; },
        querySelectorAll(selector) {
            if (selector === 'textarea[data-reminder-button]') return sources;
            assert.equal(selector, '[data-community-print]');
            return Object.values(outputs);
        },
    };
    vm.runInNewContext(script, {document, window});
    listeners.DOMContentLoaded();
    listeners.click();
    assert.deepEqual(Object.values(outputs).map(node => node.textContent), ['联系说明', '原天气\n第二行', '联系说明']);
    listeners.afterprint();
    assert.ok(Object.values(outputs).every(node => !node.textContent));
});

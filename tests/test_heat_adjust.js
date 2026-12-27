const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '../static/js/heat-adjust.js'), 'utf8');

test('恢复本机旧设置、更改选择、忽略损坏的存储值', () => {
    for (const [stored, expected] of [['-0.1', 0], ['0.1', 2], ['bad', 1], ['0.1bad', 1]]) {
        const badge = {};
        const writes = [];
        const inputs = ['-0.1', '0', '0.1'].map((value, index) => ({
            value, dataset: {level: ['极高', '高风险', '中风险'][index]},
            addEventListener(event, handler) { assert.equal(event, 'change'); this.change = handler; }
        }));
        const container = {querySelector: () => badge, querySelectorAll: () => inputs};
        const localStorage = {
            getItem(key) { assert.equal(key, 'heat_threshold_adjust'); return stored; },
            setItem(key, value) { writes.push([key, value]); }
        };
        vm.runInNewContext(script, {document: {getElementById: () => container}, localStorage});
        assert.equal(inputs[expected].checked, true);
        assert.equal(badge.textContent, '预览：' + inputs[expected].dataset.level);
        inputs[2].change();
        assert.deepEqual(writes, [['heat_threshold_adjust', '0.1']]);
        assert.equal(badge.className, 'badge bg-warning text-dark');
    }
});

test('禁用本地存储时仍能预览，页面的实际等级不会改写', () => {
    const badge = {};
    const inputs = ['-0.1', '0', '0.1'].map((value, index) => ({
        value, dataset: {level: ['极高', '高风险', '中风险'][index]},
        addEventListener(event, handler) { this.change = handler; },
    }));
    const container = {querySelector: () => badge, querySelectorAll: () => inputs};
    const blocked = () => { throw new Error('浏览器不允许保存'); };
    vm.runInNewContext(script, {
        document: {getElementById: () => container}, localStorage: {getItem: blocked, setItem: blocked},
    });
    assert.equal(badge.textContent, '预览：高风险');
    inputs[0].change();
    assert.equal(badge.textContent, '预览：极高');
    assert.equal(inputs[1].dataset.level, '高风险');
});

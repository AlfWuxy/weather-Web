const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const script = readFileSync(path.join(__dirname, '../static/js/clipboard.js'), 'utf8');

for (const mode of ['native', 'fallback', 'denied']) {
    test('微信文案复制 ' + mode, async () => {
        let listener, restore, selected = false, removed = false;
        const window = {setTimeout(callback) { restore = callback; }};
        const source = {value: '合成文本', select() { selected = true; }};
        const button = {dataset: {copyTarget: 'text'}, innerHTML: '复制行动链接说明',
            classList: {toggle() {}, remove() {}}};
        const document = {getElementById: () => source, addEventListener(_, fn) { listener = fn; },
            body: {appendChild() {}}, createElement() { return {style: {}, setAttribute() {}, focus() {},
                select() {}, remove() { removed = true; }}; }, execCommand: () => mode === 'fallback'};
        const navigator = {clipboard: {writeText: async value => {
            assert.equal(value, source.value);
            if (mode !== 'native') throw new Error('拒绝');
        }}};
        vm.runInNewContext(script, {document, navigator, window});
        await listener({target: {closest: () => button}});
        assert.equal(button.textContent, mode === 'denied' ? '请手动复制选中文字' : '已复制');
        assert.equal(selected, mode === 'denied');
        assert.equal(removed, mode !== 'native');
        restore();
        assert.equal(button.disabled, false);
        assert.equal(button.innerHTML, '复制行动链接说明');
    });
}

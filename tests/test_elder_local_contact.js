const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '../templates/action_checkin.html'), 'utf8');
const script = fs.readFileSync(path.join(__dirname, '../static/js/local-contacts.js'), 'utf8');

function openContact(initialValue) {
    assert.match(template, /filename='js\/local-contacts\.js'/);
    const fields = {};
    for (const [, id] of template.matchAll(/id="(localContact\w+|saveLocalContact)"/g)) {
        fields[id] = {value: '', addEventListener(event, fn) { this[event] = fn; }};
    }
    const storage = {
        value: initialValue,
        getItem(key) {
            assert.equal(key, 'heat_action_contact');
            return this.value;
        },
        setItem(key, value) {
            assert.equal(key, 'heat_action_contact');
            this.value = value;
        }
    };
    vm.runInNewContext(script, {
        document: {getElementById: id => fields[id]},
        localStorage: storage
    });
    return {storage, ...fields};
}

test('损坏的联系人不会中断加载或被空值覆盖', () => {
    for (const invalid of ['{', 'false', '{"phone":123}']) {
        const page = openContact(invalid);
        assert.equal(page.saveLocalContact.disabled, true);
        assert.match(page.localContactStatus.textContent, /无法读取/);
        assert.equal(page.storage.value, invalid);
    }
});

test('只在成功写入本机后显示保存结果，保留其他页面的新记录', () => {
    const page = openContact('{"name":"合成联系人"}');
    assert.equal(page.localContactName.value, '合成联系人');
    page.localContactPhone.value = '000';
    page.saveLocalContact.click();
    assert.equal(JSON.parse(page.storage.value).phone, '000');
    assert.equal(page.localContactStatus.textContent, '已保存到本机。');
    page.localContactPhone.input();
    assert.equal(page.localContactStatus.textContent, '');
    page.storage.value = '{"phone":"111"}';
    page.saveLocalContact.click();
    assert.match(page.localContactStatus.textContent, /本次未保存/);
    assert.equal(page.storage.value, '{"phone":"111"}');
    page.storage.setItem = () => { throw new Error('本机拒绝存储'); };
    page.storage.value = '{"name":"合成联系人","phone":"000"}';
    page.saveLocalContact.click();
    assert.match(page.localContactStatus.textContent, /未保存更改/);
});

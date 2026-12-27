const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '..', 'static', 'js', 'account-email-token.js'), 'utf8');
const sample = 'x'.repeat(41) + '_-';

function openPage(hash, purpose = 'verify', locked = false) {
  const form = {
    'email-token': { value: '' },
    'email-token-help': { textContent: '手动粘贴' },
    'email-purpose': { value: purpose },
  };
  const events = {};
  const history = [];
  vm.runInNewContext(script, {
    document: { getElementById: (id) => form[id] },
    window: {
      location: { hash },
      history: {
        replaceState(...args) {
          if (locked) throw new Error('不能改写地址');
          history.push(args);
        },
      },
      addEventListener: (event, listener) => { events[event] = listener; },
    },
  });
  return { field: form['email-token'], hint: form['email-token-help'], history, events };
}

for (const purpose of ['verify', 'reset']) {
  test(purpose + ' 只填验证码，地址记录和提示都不含原片段，离开页面后清空', () => {
    const page = openPage('#' + sample, purpose);
    assert.deepEqual(page.history, [[null, '', '?purpose=' + purpose]]);
    assert.equal(page.field.value, sample);
    assert.match(page.hint.textContent, /本人申请/);
    assert.ok(!page.hint.textContent.includes(sample));
    page.events.pagehide();
    assert.equal(page.field.value, '');
  });
}

test('缺少片段或浏览器禁止清理地址时，可以手动填写', () => {
  for (const page of [openPage(''), openPage('#' + sample, 'reset', true)]) {
    assert.deepEqual(page.history, []);
    assert.equal(page.field.value, '');
    assert.match(page.hint.textContent, /手动粘贴/);
  }
});

test('非法片段移除后不回显，不自动填入表单', () => {
  for (const code of [sample.slice(1), sample + 'x', sample.slice(1) + '&', 'a'.repeat(40) + '%23']) {
    const page = openPage('#' + code);
    assert.deepEqual(page.history, [[null, '', '?purpose=verify']]);
    assert.equal(page.field.value, '');
    assert.match(page.hint.textContent, /手动粘贴/);
  }
});

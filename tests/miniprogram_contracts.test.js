const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const miniRoot = path.join(__dirname, '..', 'miniprogram');
const manifest = require('../miniprogram/app.json');

function mockGlobal(t, key, value) {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, key);
  globalThis[key] = value;
  t.after(() => {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else delete globalThis[key];
  });
}

test('注册的页面、导航和标签栏图标必须存在', () => {
  assert.equal(new Set(manifest.pages).size, manifest.pages.length);
  for (const page of manifest.pages) {
    for (const extension of ['.js', '.json', '.wxml', '.wxss']) {
      assert.ok(fs.existsSync(path.join(miniRoot, page + extension)), page + extension);
    }
  }
  for (const tab of manifest.tabBar.list) {
    assert.ok(manifest.pages.includes(tab.pagePath), tab.pagePath);
    for (const icon of [tab.iconPath, tab.selectedIconPath]) {
      assert.ok(fs.existsSync(path.join(miniRoot, icon)), icon);
    }
  }
});

test('缺少 API 地址时小程序停止请求并提示配置错误', async (t) => {
  const config = require('../miniprogram/config');
  const { api } = require('../miniprogram/utils/request');
  t.mock.method(config, 'getApiBaseUrl', () => '');
  mockGlobal(t, 'wx', { request: () => assert.fail('缺少 API 地址时发出了请求') });
  await assert.rejects(api({ path: '/mp/api/v1/pending' }), { code: 'miniapp_api_base_missing' });
});

test('小程序发布配置使用 HTTPS API 地址', () => {
  const { getApiBaseUrl } = require('../miniprogram/config');
  const url = new URL(getApiBaseUrl());
  assert.equal(url.protocol, 'https:');
  assert.ok(url.hostname);
});

test('旧版话术复制成功后提交兼容的事件', async (t) => {
  let page;
  const requests = [];
  const message = '本地测试话术';
  mockGlobal(t, 'Page', (definition) => { page = definition; });
  mockGlobal(t, 'wx', {
    getStorageSync: () => 'local-test-token',
    setClipboardData: ({ data, success }) => {
      assert.equal(data, message);
      success();
    },
    request: ({ url, method, data, success }) => {
      requests.push({ path: new URL(url).pathname, method, data });
      success({ statusCode: 200, data: { success: true } });
    },
    showToast: () => {},
  });
  require('../miniprogram/pages/template/index');
  Object.assign(page.data, { pairId: 123, message });
  await page.copyMessage();
  assert.deepEqual(requests, [{
    path: '/mp/api/v1/events',
    method: 'POST',
    data: { event_type: 'template_copy', pair_id: 123 },
  }]);
});

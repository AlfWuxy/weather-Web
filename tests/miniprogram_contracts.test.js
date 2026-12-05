const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const miniRoot = path.join(__dirname, '..', 'miniprogram');
const manifest = require('../miniprogram/app.json');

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
  const previousWx = globalThis.wx;
  t.after(() => {
    if (previousWx === undefined) delete globalThis.wx;
    else globalThis.wx = previousWx;
  });
  globalThis.wx = { request: () => assert.fail('缺少 API 地址时发出了请求') };
  await assert.rejects(api({ path: '/mp/api/v1/pending' }), { code: 'miniapp_api_base_missing' });
});

test('小程序发布配置使用 HTTPS API 地址', () => {
  const { getApiBaseUrl } = require('../miniprogram/config');
  const url = new URL(getApiBaseUrl());
  assert.equal(url.protocol, 'https:');
  assert.ok(url.hostname);
});

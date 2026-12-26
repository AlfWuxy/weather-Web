const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

function source(file) {
  return fs.readFileSync(path.join(__dirname, '../miniprogram', file), 'utf8');
}

function host() {
  const state = { token: 'fixture-current', calls: [], routes: [], toasts: [], copies: 0 };
  const wx = {
    getStorageSync: () => state.token,
    setStorageSync: (_, value) => { state.token = value; },
    removeStorageSync: () => { state.token = ''; },
    request: (options) => state.calls.push(options),
    reLaunch: ({ url }) => state.routes.push(url),
    navigateBack: () => state.routes.push('back'),
    showToast: ({ title }) => state.toasts.push(title),
    showModal: ({ title }) => state.toasts.push(title),
    setClipboardData: ({ success }) => { state.copies++; success(); },
  };
  function moduleFor(file, dependencies) {
    const module = { exports: {} };
    vm.runInNewContext(source(file), { module, wx, require: (key) => dependencies[key] });
    return module.exports;
  }
  const request = moduleFor('utils/request.js', { '../config': { API_BASE_URL: 'fixture:' } });
  const binding = moduleFor('utils/binding.js', { './request': request });
  function mount(name) {
    let page;
    const dependencies = { '../../utils/request': request, '../../utils/binding': binding };
    vm.runInNewContext(source('pages/' + name + '/index.js'), {
      wx, require: (key) => dependencies[key], Page: (value) => { page = value; },
    });
    page.setData = (values) => Object.assign(page.data, values);
    return page;
  }
  function open(page, options = {}) {
    const loaded = page.onLoad?.(options);
    const shown = page.onShow?.();
    return Promise.all([loaded, shown]);
  }
  return { state, mount, open, binding, wx };
}

const elder = { pair_id: 1, location_query: '示例地区', member: { name: '家人', chronic_diseases: [] },
  today: { weather_available: true, trigger: 'cold', temperature_min: 0, temperature_max: 5 } };
const fixtures = {
  elders: [elder], alerts: { warnings: [{ title: '示例预警' }], weather: elder.today, location: {} },
  template: [elder], 'elder-edit': [elder], settings: { wxpusher_uid: null, push_enabled: false },
};
const pair = { pair_id: '1' };
function ok(call, data) {
  call.success({ statusCode: 200, data: { success: true, data, page: 1, has_more: false } });
}
function denied(call) { call.success({ statusCode: 401, data: { success: false, error: 'unauthorized' } }); }
function offline(call) { call.fail({ errMsg: 'fixture offline' }); }

test('设置页只发送一次写入，按服务端回执显示实际开关', async () => {
  const { state, mount, open } = host();
  const page = mount('settings');
  const first = open(page);
  ok(state.calls[0], fixtures.settings);
  await first;
  page.onToggle({ detail: { value: true } });
  const save = page.onSave();
  page.onSave();
  assert.equal(state.calls.length, 2);
  assert.equal(state.calls[1].data.push_enabled, true);
  ok(state.calls[1], { wxpusher_uid: null, push_enabled: false });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(state.calls.length, 2);
  await save;
  assert.equal(page.data.pushEnabled, false);
  assert.equal(page.data.busy, false);
  assert.match(state.toasts.at(-1), /未开启.*接收码/);

  page.onUid({ detail: { value: 'UID_INPUT' } });
  page.onToggle({ detail: { value: true } });
  const retry = page.onSave();
  ok(state.calls[2], { wxpusher_uid: 'UID_INPUT', push_enabled: true });
  await retry;
  assert.equal(page.data.wxpusherUid, 'UID_INPUT');
  assert.equal(page.data.pushEnabled, true);
  assert.equal(state.toasts.at(-1), '已保存');
});

test('设置保存遇到限流或无效回执时保留草稿，可重试', async () => {
  const { state, mount, open } = host();
  const page = mount('settings');
  const first = open(page);
  ok(state.calls[0], fixtures.settings);
  await first;
  page.onUid({ detail: { value: 'UID_DRAFT' } });
  for (const response of [
    { statusCode: 429, data: { success: false } },
    { statusCode: 200, data: { success: true, data: {} } },
    { statusCode: 200, data: { success: true, data: { wxpusher_uid: null, push_enabled: true } } },
  ]) {
    const priorCalls = state.calls.length;
    const save = page.onSave();
    state.calls.at(-1).success(response);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(state.calls.length, priorCalls + 1);
    await save;
    assert.equal(page.data.busy, false);
    assert.equal(page.data.ready, true);
    assert.equal(page.data.wxpusherUid, 'UID_DRAFT');
    assert.equal(state.token, 'fixture-current');
    assert.equal(state.toasts.at(-1), '保存失败');
  }
});

test('历史开启但无接收码的设置可修复，回执与草稿不同会提示', async () => {
  const { state, mount, open } = host();
  const page = mount('settings');
  const first = open(page);
  ok(state.calls[0], { wxpusher_uid: '  ', push_enabled: true });
  await first;
  assert.equal(page.data.ready, true);
  assert.equal(page.data.pushEnabled, false);
  assert.equal(page.data.wxpusherUid, '');
  assert.match(state.toasts.at(-1), /接收码/);
  page.onUid({ detail: { value: 'UID_DRAFT' } });
  const save = page.onSave();
  ok(state.calls[1], { wxpusher_uid: 'UID_DRAFT', push_enabled: true });
  await save;
  assert.equal(page.data.pushEnabled, true);
  assert.match(state.toasts.at(-1), /仍.*开启/);
  const retry = page.onSave();
  ok(state.calls[2], { wxpusher_uid: 'UID_EFFECTIVE', push_enabled: true });
  await retry;
  assert.equal(page.data.wxpusherUid, 'UID_EFFECTIVE');
  assert.match(state.toasts.at(-1), /接收码.*核对/);
});

for (const mode of ['settings', 'create', 'edit']) {
  test(mode + ' 表单发送对象，正文被拒绝后保留草稿和当前绑定', async () => {
    const { state, mount, open } = host();
    const settings = mode === 'settings';
    const page = mount(settings ? 'settings' : 'elder-edit');
    const init = open(page, mode === 'create' ? { mode: 'create' } : pair);
    if (mode !== 'create') ok(state.calls[0], settings ? fixtures.settings : [elder]);
    await init;
    if (settings) page.onUid({ detail: { value: 'UID_DRAFT' } });
    else {
      if (mode === 'create') page.onName({ detail: { value: '测试成员' } });
      page.onLocation({ detail: { value: '草稿地点' } });
    }
    const saving = page.onSave();
    const write = state.calls.at(-1);
    assert.equal(write.method, mode === 'create' ? 'POST' : 'PATCH');
    assert.equal(write.header['Content-Type'], 'application/json');
    assert.equal(typeof write.data, 'object');
    assert.equal(settings ? write.data.wxpusher_uid : write.data.location_query, settings ? 'UID_DRAFT' : '草稿地点');
    write.success({ statusCode: 400, data: { success: false, error: 'invalid_payload' } });
    await saving;
    assert.equal(state.toasts.at(-1), '保存失败');
    assert.equal(page.data.busy, false);
    assert.equal(page.data.ready, true);
    assert.equal(settings ? page.data.wxpusherUid : page.data.locationQuery, settings ? 'UID_DRAFT' : '草稿地点');
    assert.equal(state.token, 'fixture-current');
    assert.deepEqual(state.routes, []);
  });
}

function accepted(name, page) {
  if (name === 'elders') return page.data.elders.length > 0;
  if (name === 'alerts') return Boolean(page.data.warnings?.length);
  if (name === 'template') return Boolean(page.data.message);
  if (name === 'elder-edit') return Boolean(page.data.locationQuery);
  return Boolean(page.data.ready);
}

for (const name of Object.keys(fixtures)) {
  test(name + ' 的前台 401 返回绑定页，网络失败可以重新打开', async () => {
    const { state, mount, open } = host();
    const page = mount(name);
    const first = open(page, pair);
    assert.equal(state.calls.length, 1);
    offline(state.calls[0]); await first;
    assert.equal(state.token, 'fixture-current');
    assert.equal(state.routes.length, 0);
    assert.equal(page.data.loadError, true);
    page.onHide?.();
    const recovered = page.onShow();
    ok(state.calls[1], fixtures[name]); await recovered;
    assert.equal(accepted(name, page), true);
    page.onHide();
    const expiry = page.onShow();
    denied(state.calls[2]); await expiry;
    assert.equal(state.token, '');
    assert.deepEqual(state.routes, ['/pages/bind-token/index']);
  });

  test(name + ' 忽略隐藏、卸载或换绑时返回的旧资料和 401', async () => {
    for (const transition of ['hide', 'unload', 'rebind']) {
      for (const result of ['success', '401']) {
        const { state, mount, open } = host();
        const page = mount(name);
        const pending = open(page, pair);
        if (transition === 'hide') page.onHide?.();
        if (transition === 'unload') page.onUnload?.();
        if (transition === 'rebind') state.token = 'fixture-new';
        if (result === '401') denied(state.calls[0]);
        else ok(state.calls[0], fixtures[name]);
        await pending;
        assert.equal(accepted(name, page), false, transition + ' ' + result);
        assert.equal(state.token, transition === 'rebind' ? 'fixture-new' : 'fixture-current');
        assert.deepEqual(state.routes, []);
        assert.deepEqual(state.toasts, []);
      }
    }
  });
}

test('老人列表同凭证的新请求已成功，旧请求的 401 保留绑定和新数据', async () => {
  const { state, mount, open } = host();
  const page = mount('elders');
  const earlier = open(page);
  const newer = page.onShow();
  ok(state.calls[1], fixtures.elders);
  await newer;
  assert.equal(page.data.elders[0].pair_id, elder.pair_id);

  denied(state.calls[0]);
  await earlier;
  assert.equal(state.token, 'fixture-current');
  assert.deepEqual(state.routes, []);
  assert.equal(page.data.elders[0].pair_id, elder.pair_id);
  assert.equal(page.data.loadError, false);
});

for (const name of ['settings', 'elder-edit']) {
  test(name + ' 等待已加载的表单才能提交，失败和换绑后拒绝旧表单', async () => {
    const { state, mount, open } = host();
    const page = mount(name);
    const read = open(page, pair);
    if (name === 'elder-edit') page.onLocation({ detail: { value: '示例地区' } });
    page.onSave();
    assert.equal(state.calls.length, 1);
    offline(state.calls[0]); await read;
    await page.onSave(); assert.equal(state.calls.length, 1);
    page.onHide();
    const fresh = page.onShow();
    ok(state.calls[1], fixtures[name]); await fresh;
    state.token = 'fixture-new';
    await page.onSave(); assert.equal(state.calls.length, 2);
  });

  test(name + ' 已加载的表单允许保存，当前保存请求的 401 返回绑定页', async () => {
    const { state, mount, open } = host();
    const page = mount(name); const init = open(page, pair);
    ok(state.calls[0], fixtures[name]); await init;
    const write = page.onSave();
    assert.equal(state.calls[1].method, 'PATCH');
    denied(state.calls[1]); await write;
    assert.equal(state.token, '');
    assert.deepEqual(state.routes, ['/pages/bind-token/index']);
  });
}

test('编辑页取消后迟到的成功结果不能再次返回', async () => {
  const { state, mount, open } = host();
  const page = mount('elder-edit'); const init = open(page, pair);
  ok(state.calls[0], [elder]); await init;
  const write = page.onSave(); page.onCancel();
  ok(state.calls[1], {}); await write;
  assert.deepEqual(state.routes, ['back']);
  assert.deepEqual(state.toasts, []);
});

test('新增页用当前账号创建，提交中重复点击仅发送一次', async () => {
  const { state, mount, open } = host();
  const page = mount('elder-edit'); await open(page, { mode: 'create' });
  page.onName({ detail: { value: '家人' } }); page.onLocation({ detail: { value: '示例地区' } });
  const save = page.onSave(); page.onSave();
  assert.equal(state.calls.length, 1); assert.equal(state.calls[0].method, 'POST');
  ok(state.calls[0], { pair_id: 1 }); await save;
  assert.deepEqual(state.routes, ['back']);
});

test('话术只在原绑定和前台页面复制，复制遥测的 401 不改变绑定', async () => {
  const { state, mount, open } = host();
  const page = mount('template'); const init = open(page, pair);
  ok(state.calls[0], [elder]); await init;
  await page.copyMessage(); assert.equal(state.copies, 1); denied(state.calls[1]);
  assert.equal(state.token, 'fixture-current'); assert.deepEqual(state.routes, []);
  state.token = 'fixture-new'; await page.copyMessage();
  assert.equal(state.copies, 1); assert.equal(state.calls.length, 2);
});

test('候选校验 401 保留原绑定，主动撤销网络失败可重试', async () => {
  const { state, binding } = host();
  const bind = binding.bindToken('fixture-candidate'); denied(state.calls[0]);
  await assert.rejects(bind, /unauthorized/); assert.equal(state.token, 'fixture-current');
  const failed = binding.revokeBinding(); offline(state.calls[1]); await assert.rejects(failed);
  assert.equal(state.token, 'fixture-current');
  const retry = binding.revokeBinding(); denied(state.calls[2]); assert.equal(await retry, true);
  assert.equal(state.token, ''); assert.deepEqual(state.routes, []);
});

test('同一凭证重新绑定后，上一轮的 401 不能清除新的绑定', async () => {
  const { state, mount, open, binding } = host();
  const page = mount('alerts');
  const earlier = open(page, pair);
  const bind = binding.bindToken('fixture-current');
  ok(state.calls[1], {}); await bind;
  denied(state.calls[0]); await earlier;
  assert.equal(state.token, 'fixture-current');
  assert.deepEqual(state.routes, []);
});

test('原页面关闭后，迟到的剪贴板回调不再弹提示或上报事件', async () => {
  const { state, wx, mount, open } = host();
  const page = mount('template'); const loaded = open(page, pair);
  ok(state.calls[0], [elder]); await loaded;
  let finish;
  wx.setClipboardData = ({ success }) => { finish = success; };
  const copy = page.copyMessage(); page.onUnload(); finish(); await copy;
  assert.equal(state.calls.length, 1); assert.deepEqual(state.toasts, []);
});

test('已发保存完成后才重新读取设置，隐藏期间不回放写操作', async () => {
  const { state, mount, open } = host();
  const page = mount('settings'); const first = open(page);
  ok(state.calls[0], fixtures.settings); await first;
  page.onUid({ detail: { value: 'fixture-new-uid' } });
  const save = page.onSave(); page.onHide(); const shown = page.onShow();
  assert.equal(state.calls.length, 2); assert.equal(page.data.loading, true);
  ok(state.calls[1], {}); await save; await new Promise((resolve) => setImmediate(resolve));
  assert.equal(state.calls[2].method, 'GET');
  ok(state.calls[2], { wxpusher_uid: 'fixture-new-uid', push_enabled: false }); await shown;
  assert.equal(page.data.wxpusherUid, 'fixture-new-uid'); assert.deepEqual(state.toasts, []);
});

test('退出绑定期间重新打开设置，确认撤销后回到绑定页', async () => {
  const { state, mount, open } = host();
  const page = mount('settings'); const first = open(page);
  ok(state.calls[0], fixtures.settings); await first;
  const quit = page.logout(); page.onHide(); const shown = page.onShow();
  assert.equal(state.calls.length, 2);
  ok(state.calls[1], { revoked: true }); await Promise.all([quit, shown]);
  assert.equal(state.token, ''); assert.deepEqual(state.routes, ['/pages/bind-token/index']);
});

test('在新增保存结果返回前重新打开，不会提前启用新表单', async () => {
  const { state, mount, open } = host();
  const page = mount('elder-edit'); await open(page, { mode: 'create' });
  page.onName({ detail: { value: '家人' } }); page.onLocation({ detail: { value: '示例地区' } });
  const save = page.onSave(); page.onHide(); const shown = page.onShow();
  assert.equal(page.data.ready, false);
  ok(state.calls[0], { pair_id: 1 }); await Promise.all([save, shown]);
  assert.equal(page.data.ready, true); assert.equal(page.data.name, '');
  assert.equal(state.calls.length, 1); assert.deepEqual(state.routes, []);
});

test('编辑资料缺少成员字段时不启用保存，已核验的空慢病列表可以提交', async () => {
  const { state, mount, open } = host();
  const page = mount('elder-edit'); const init = open(page, pair);
  ok(state.calls[0], [{ pair_id: 1, location_query: '示例地区' }]); await init;
  assert.equal(page.data.ready, false); assert.equal(page.data.loadError, true);
  await page.onSave(); assert.equal(state.calls.length, 1);
  const retry = page.refresh(); ok(state.calls[1], [elder]); await retry;
  assert.equal(page.data.ready, true);
});

test('设置页首读被撤销操作替代后断网，有可用的重试入口', async () => {
  const { state, mount, open } = host();
  const page = mount('settings'); const reading = open(page);
  const quit = page.logout(); offline(state.calls[1]); await quit;
  ok(state.calls[0], { wxpusher_uid: 'old', push_enabled: true }); await reading;
  assert.equal(page.data.ready, false); assert.equal(page.data.loadError, true);
  const retry = page.refresh(); ok(state.calls[2], fixtures.settings); await retry;
  assert.equal(page.data.ready, true); assert.equal(page.data.wxpusherUid, '');
});

test('接口的 503 错误文字不能替代实际 HTTP 401', async () => {
  const { state, mount, open, binding } = host();
  const unavailable = (call) => call.success({ statusCode: 503, data: { success: false, error: 'unauthorized' } });
  const page = mount('settings'); const read = open(page);
  unavailable(state.calls[0]); await read;
  assert.equal(state.token, 'fixture-current'); assert.deepEqual(state.routes, []);
  assert.equal(page.data.loadError, true);
  const quit = binding.revokeBinding(); unavailable(state.calls[1]);
  await assert.rejects(quit); assert.equal(state.token, 'fixture-current');
});

for (const returnFirst of [true, false]) {
  test('新增提交断网保留原账号草稿和结果提示，返回先于断网为 ' + returnFirst, async () => {
    const { state, mount, open } = host();
    const page = mount('elder-edit'); await open(page, { mode: 'create' });
    page.onName({ detail: { value: '草稿' } }); page.onLocation({ detail: { value: '地点' } });
    const save = page.onSave(); page.onHide();
    let shown;
    if (returnFirst) shown = page.onShow();
    offline(state.calls[0]); await save;
    if (!returnFirst) shown = page.onShow();
    await shown;
    assert.equal(page.data.ready, true); assert.equal(page.data.name, '草稿');
    assert.equal(page.data.locationQuery, '地点'); assert.equal(page.data.saveUnconfirmed, true);
    assert.equal(state.calls.length, 1); assert.deepEqual(state.routes, []);
    page.onHide(); state.token = 'fixture-new'; await page.onShow();
    assert.equal(page.data.name, ''); assert.equal(page.data.locationQuery, '');
  });
}

test('候选绑定页隐藏或卸载后，迟到的验证不会落盘、跳转或提示', async () => {
  for (const transition of ['onHide', 'onUnload']) {
    for (const reply of [ok, denied, offline]) {
      const { state, mount, open } = host();
      const page = mount('bind-token'); await open(page);
      page.onInput({ detail: { value: 'fixture-candidate' } }); const binding = page.onBind();
      page[transition]?.(); reply(state.calls[0], fixtures.settings); await binding;
      assert.equal(state.token, 'fixture-current'); assert.deepEqual(state.routes, []);
      assert.deepEqual(state.toasts, []);
    }
  }
});

test('前台候选 401 与断网分别提示，恢复后只进入一次', async () => {
  const { state, mount, open } = host(); const page = mount('bind-token');
  await open(page); page.onInput({ detail: { value: 'fixture-candidate' } });
  const first = page.onBind(); offline(state.calls[0]); await first;
  assert.doesNotMatch(state.toasts[0], /无效|过期/); assert.match(state.toasts[0], /重试/);
  const second = page.onBind(); denied(state.calls[1]); await second;
  assert.match(state.toasts[1], /无效|过期/); assert.equal(state.token, 'fixture-current');
  const third = page.onBind(); ok(state.calls[2], fixtures.settings); await third;
  assert.equal(state.token, 'fixture-candidate');
  assert.deepEqual(state.routes, ['/pages/elders/index']);
});

test('设置页重开并等待写入期间重复点退出只撤销一次', async () => {
  const { state, mount, open } = host(); const page = mount('settings');
  const first = open(page); ok(state.calls[0], fixtures.settings); await first;
  const quit = page.logout(); page.onHide(); const shown = page.onShow();
  const duplicate = page.logout();
  assert.equal(page.data.busy, true); assert.equal(state.calls.length, 2);
  ok(state.calls[1], { revoked: true }); await Promise.all([quit, shown, duplicate]);
  assert.equal(state.token, ''); assert.deepEqual(state.routes, ['/pages/bind-token/index']);
});

test('编辑接口显式无关联成员时仍可保存所在地', async () => {
  const { state, mount, open } = host(); const page = mount('elder-edit');
  const read = open(page, pair); ok(state.calls[0], [{ pair_id: 1, location_query: '原地点', member: null }]);
  await read; assert.equal(page.data.ready, true);
  page.onLocation({ detail: { value: '新地点' } });
  const save = page.onSave();
  assert.equal(state.calls[1].data.location_query, '新地点');
  assert.deepEqual(Array.from(state.calls[1].data.chronic_diseases), []);
  ok(state.calls[1], {}); await save; assert.deepEqual(state.routes, ['back']);
});

test('候选页明确解除绑定后重开，等候同一撤销并刷新输入', async () => {
  const { state, mount, open } = host(); const page = mount('bind-token'); await open(page);
  const first = page.onClear(); page.onHide(); const shown = page.onShow();
  const repeated = page.onClear();
  assert.equal(page.data.busy, true); assert.equal(state.calls.length, 1);
  ok(state.calls[0], { revoked: true }); await Promise.all([first, shown, repeated]);
  assert.equal(page.data.tokenInput, ''); assert.equal(page.data.busy, false);
  assert.deepEqual(state.routes, []);
});

for (const parent of ['elders', 'create']) {
  test('返回 ' + parent + ' 页面时等待其他页面已发出的撤销', async () => {
    const { state, mount, open } = host();
    const origin = mount(parent === 'create' ? 'elder-edit' : 'elders');
    const first = open(origin, parent === 'create' ? { mode: 'create' } : {});
    if (parent === 'elders') ok(state.calls[0], [elder]);
    await first; origin.onHide();
    const settings = mount('settings'); const detail = open(settings);
    ok(state.calls.at(-1), fixtures.settings); await detail;
    const quit = settings.logout(); const revoke = state.calls.at(-1);
    settings.onUnload(); const count = state.calls.length; const again = origin.onShow();
    assert.equal(state.calls.length, count); assert.equal(origin.data.busy, true);
    ok(revoke, { revoked: true }); await Promise.all([quit, again]);
    assert.equal(state.token, ''); assert.deepEqual(state.routes, ['/pages/bind-token/index']);
    assert.equal(parent === 'elders' ? origin.data.elders.length : Number(origin.data.ready), 0);
  });
}

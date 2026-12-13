// 仅合成小程序报文。模拟一次求助在原业务日、跨午夜和重新绑定后的处理。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.join(__dirname, '../miniprogram', name), 'utf8');
const day = '2026-09-07';
const earlier = '2026-09-06';
const refA = 'a'.repeat(32);
const refB = 'b'.repeat(32);

function row(date, ref, ack = false, verified = false) {
  return {
    date, ref, help_requested: true, help_acknowledged: ack,
    caregiver_verified: verified, closed: false,
  };
}
function pair(id, rounds, today = {}) {
  const current = rounds.find(item => item.date === day);
  return {
    pair_id: id, elder_label: '母亲', pending_help: rounds, unverified_help_days: [],
    today: {
      delivered: false, seen: true, understood: false, self_reported: false,
      help_requested: !!current, help_acknowledged: !!(current && current.help_acknowledged),
      caregiver_verified: !!(current && current.caregiver_verified), closed: false, ...today,
    },
  };
}
const batch = (...pairs) => ({ pairs, business_day: day });
const tap = item => ({ currentTarget: { dataset: { key: item.key } } });
const reply = (date, stage) => ({ business_day: date, state: { [stage]: true }, summary_updated: true });

function setup(...responses) {
  const calls = [], toasts = [], badges = [], navigation = [];
  let page;
  const storage = { api_token: 'synthetic-a' };
  const wx = {
    getStorageSync(key) { return storage[key]; },
    setStorageSync(key, value) { storage[key] = value; },
    showToast({ title }) { toasts.push(title); },
    setTabBarBadge({ text }) { badges.push(text); },
    removeTabBarBadge() { badges.push(''); },
    navigateTo({ url }) { navigation.push(url); },
    reLaunch({ url }) { navigation.push(url); },
    stopPullDownRefresh() {},
  };
  const request = {
    async api(args) {
      calls.push(JSON.parse(JSON.stringify(args)));
      if (!responses.length) throw new Error('unexpected_request');
      const result = await responses.shift();
      if (result instanceof Error) throw result;
      return result;
    },
    isUnauthorizedError(error) { return error.code === 'unauthorized'; },
  };
  const module = { exports: {} };
  vm.runInNewContext(read('utils/pendingBadge.js'), { require: () => request, wx, module });
  vm.runInNewContext(read('pages/pending/index.js'), {
    wx, Page: controller => { page = controller; },
    require: name => name.endsWith('/request') ? request : module.exports,
  });
  page.setData = value => Object.assign(page.data, value);
  return { page, calls, toasts, badges, storage, navigation, badge: module.exports };
}

test('同户两条分开确认，角标直到对应日结案才减少', async () => {
  const old = row(earlier, refA);
  const latest = row(day, refB);
  const mark = row(earlier, refA, true);
  const { page, calls, badges, toasts } = setup(
    batch(pair(7, [old, latest])), reply(earlier, 'help_acknowledged'), batch(pair(7, [mark, latest])),
    reply(earlier, 'closed'), batch(pair(7, [latest])),
  );
  await page.onShow();
  const [first, second] = page.data.openHelp;
  assert.equal(first.current, false);
  assert.equal(second.current, true);
  assert.equal(first.date, earlier);
  assert.notEqual(first.key, second.key);
  assert.equal(JSON.stringify(page.data).includes(refA), false);
  assert.equal(page.data.closable.length, 0);
  assert.equal(await page.onClose(tap(first)), false);
  assert.equal(await page.onAck(tap(first)), true);
  assert.equal(calls[1].path, '/mp/api/v1/pairs/7/events');
  assert.deepEqual(calls[1].data, { stage: 'help_acknowledged', business_day: earlier, help_ref: refA });
  assert.equal(page.data.openHelp[0].date, day);
  assert.equal(page.data.closable[0].date, earlier);
  assert.equal(await page.onAck(tap(second)), false);
  assert.equal(await page.onClose(tap(page.data.closable[0])), true);
  assert.deepEqual(calls[3].data, { stage: 'closed', business_day: earlier, help_ref: refA });
  assert.deepEqual(badges, ['2', '2', '1']);
  assert.deepEqual(toasts, ['已记录', '已记录']);
  assert.equal(page.data.closable.length, 0);
  assert.equal(page.data.openHelp.length, 1);
  assert.equal(calls.length, 5);
});

test('未确认的求助即使已核验也只进待确认，不同时展示结案或转告上一日', async () => {
  const { page, calls } = setup(batch(pair(1, [row(earlier, refA), row(day, refB, false, true)],
    { self_reported: true })));
  await page.onShow();
  assert.equal(page.data.openHelp.length, 2);
  assert.equal(page.data.toVerify.length + page.data.closable.length, 0);
  page.openDeliver(tap(page.data.openHelp[0]));
  assert.equal(page.data.pickerVisible, false);
  assert.equal(await page.onVerify(tap(page.data.openHelp[1])), false);
  assert.equal(calls.length, 1);
});

test('同一天第二轮求助沿用新标记，拒绝旧页面按钮', async () => {
  const t = setup(
    batch(pair(3, [row(day, refA, true)])),
    Object.assign(new Error(), { code: 'invalid_transition' }),
    batch(pair(3, [row(day, refB)])),
    reply(day, 'help_acknowledged'),
    batch(pair(3, [row(day, refB, true)])),
  );
  await t.page.onShow();
  const older = tap(t.page.data.closable[0]);
  assert.equal(await t.page.onClose(older), false);
  assert.equal(t.toasts.includes('已记录'), false);
  assert.equal(t.page.data.closable.length, 0);
  assert.equal(t.page.data.openHelp.length, 1);
  assert.equal(await t.page.onClose(older), false);
  assert.equal(await t.page.onAck(tap(t.page.data.openHelp[0])), true);
  assert.equal(t.calls[1].data.help_ref, refA);
  assert.equal(t.calls[3].data.help_ref, refB);
});

test('普通任务和核验后结案均绑定原日期与明确的空标记', async () => {
  const t = setup(
    batch(pair(8, [], { self_reported: true })),
    reply(day, 'caregiver_verified'),
    batch(pair(8, [], { caregiver_verified: true })),
    reply(day, 'closed'),
    batch(pair(8, [], { caregiver_verified: true, closed: true })),
  );
  await t.page.onShow();
  await t.page.onVerify(tap(t.page.data.toVerify[0]));
  await t.page.onClose(tap(t.page.data.closable[0]));
  assert.deepEqual(t.calls[1].data, { stage: 'caregiver_verified', business_day: day, help_ref: '' });
  assert.deepEqual(t.calls[3].data, { stage: 'closed', business_day: day, help_ref: '' });
  assert.equal(t.page.data.openHelp.length + t.page.data.toVerify.length + t.page.data.closable.length, 0);
});

test('同名家人按钮保留不同关系，转告只发当天的封闭选项', async () => {
  const sample = batch(pair(17, [row(day, refA)]), pair(31, [row(day, refB)]));
  const t = setup(sample, reply(day, 'delivered'), sample);
  await t.page.onShow();
  const [a, b] = t.page.data.openHelp;
  assert.notEqual(a.position, b.position);
  t.page.checkMember(tap(b));
  assert.deepEqual(t.navigation, ['/pages/elder-edit/index?pair_id=31']);
  t.page.openDeliver(tap(b));
  assert.equal(await t.page.confirmDeliver(), false);
  assert.equal(t.calls.length, 1);
  t.page.onRoleChange({ detail: { value: '1' } });
  assert.equal(await t.page.confirmDeliver(), false);
  t.page.onChannelChange({ detail: { value: 1 } });
  assert.equal(await t.page.confirmDeliver(), true);
  assert.equal(t.calls[1].path, '/mp/api/v1/pairs/31/events');
  assert.deepEqual(t.calls[1].data, {
    stage: 'delivered', business_day: day, messenger_role: 'child', channel: 'wechat_text',
  });
  assert.equal(t.page.data.pickerVisible, false);
  assert.equal(JSON.stringify(t.storage).includes('ref'), false);
  t.page.openDeliver(tap(t.page.data.openHelp[0]));
  assert.equal(t.page.data.channelIndex, 0);
  assert.equal(t.page.data.roleIndex, 0);
});

test('旧版响应、错误日期、重复条目和资料缺失不会显示成空列表', async () => {
  const a = row(earlier, refA);
  const b = row(day, refB);
  for (const bad of [
    {}, { pairs: [pair(1, [])] }, { business_day: day },
    batch({ ...pair(1, [a]), pending_help: undefined }),
    batch({ ...pair(1, []), today: {} }), batch(pair(1, [{ ...a, ref: 'bad' }])),
    batch(pair(1, [a, a])), batch(pair(1, [a, { ...a, ref: refB }])),
    batch(pair(1, [a]), pair(2, [a])), batch(pair(1, []), pair(1, [])),
    batch(pair(1, [b], { help_acknowledged: true })), batch(pair(1, [a], { help_requested: true })),
    batch(pair(1, [{ ...b, date: '2026-02-29' }])), batch(pair(1, [{ ...b, date: '2026-09-08' }])),
    new Error('offline'),
  ]) {
    const t = setup(bad);
    await t.page.onShow();
    assert.equal(t.page.data.failed, true);
    assert.equal(t.page.data.loading, false);
    assert.deepEqual(t.badges, ['?']);
  }
});

test('隐藏、账号切换和迟来的旧包不会显示或写入上一户的数据', async () => {
  let done;
  const loading = new Promise(resolve => { done = resolve; });
  const t = setup(loading, batch(pair(2, [])), batch(pair(3, [row(day, refB)])));
  const first = t.page.onShow();
  t.page.onHide();
  t.storage.api_token = 'synthetic-b';
  await t.page.onShow();
  done(batch(pair(1, [row(earlier, refA)])));
  await first;
  assert.equal(t.page.data.openHelp.length, 0);
  assert.deepEqual(t.badges, ['']);
  await t.page.onShow();
  const seen = t.page.data.openHelp[0];
  t.storage.api_token = 'synthetic-c';
  assert.equal(await t.page.onAck(tap(seen)), false);
  assert.equal(t.page.data.failed, true);
  assert.equal(t.calls.length, 3);
  assert.equal(t.page.actions.size, 0);
  t.page.onHide();
  assert.equal(t.page.data.openHelp.length, 0);
});

test('写入过程中重复按键只提交一次，切换账户后不显示成功', async () => {
  let done;
  const loading = new Promise(resolve => { done = resolve; });
  const t = setup(batch(pair(1, [row(day, refA)])), loading);
  await t.page.onShow();
  const action = tap(t.page.data.openHelp[0]);
  const first = t.page.onAck(action);
  assert.equal(await t.page.onAck(action), false);
  t.storage.api_token = 'synthetic-b';
  done(reply(day, 'help_acknowledged'));
  await first;
  assert.deepEqual(t.toasts, []);
  assert.equal(t.calls.length, 2);
  assert.equal(t.page.data.failed, true);
});

test('成功包也必须匹配提交的日期与阶段，读取失败保留待核提示', async () => {
  for (const result of [{}, reply(day, 'closed'), reply(earlier, 'help_acknowledged')]) {
    const t = setup(batch(pair(1, [row(day, refA)])), result, new Error('offline'));
    await t.page.onShow();
    assert.equal(await t.page.onAck(tap(t.page.data.openHelp[0])), false);
    assert.equal(t.toasts.includes('已记录'), false);
    assert.equal(t.page.data.failed, true);
    assert.equal(t.page.data.openHelp.length, 0);
  }
});

test('旧账号的角标结果不得覆盖新账号当前数字', async () => {
  let done;
  const loading = new Promise(resolve => { done = resolve; });
  const t = setup(loading, batch(pair(2, [])));
  const first = t.badge.refreshPendingBadge();
  t.storage.api_token = 'synthetic-b';
  assert.equal(await t.badge.refreshPendingBadge(), 0);
  done(batch(pair(1, [row(day, refA)])));
  await first;
  assert.deepEqual(t.badges, ['']);
});

test('旧日报求助只有日期时明确待核，角标和可操作条目分开', async () => {
  const t = setup(
    batch({ ...pair(2, [], { caregiver_verified: true }), unverified_help_days: [day] }),
    batch({ ...pair(2, [row(day, refB)]), unverified_help_days: [earlier] }),
    batch({ ...pair(2, [row(day, refB)]), unverified_help_days: [day] }),
  );
  await t.page.onShow();
  assert.deepEqual(t.badges, ['?']);
  assert.equal(t.page.data.missing[0].date, day);
  assert.equal(t.page.data.openHelp.length + t.page.data.closable.length, 0);
  assert.equal(await t.page.onAck(tap(t.page.data.missing[0])), false);
  await t.page.onShow();
  assert.deepEqual(t.badges, ['?', '1+']);
  assert.equal(t.page.data.missing[0].date, earlier);
  assert.equal(t.page.data.openHelp[0].date, day);
  await t.page.onShow();
  assert.equal(t.page.data.failed, true);
});

test('模板沿用唯一卡片键与原业务日', () => {
  const markup = read('pages/pending/index.wxml');
  assert.match(markup, /item\.date/);
  assert.equal((markup.match(/wx:key="key"/g) || []).length, 4);
  assert.equal((markup.match(/data-key="{{item\.key}}"/g) || []).length, 5);
  assert.doesNotMatch(markup, /help_ref|data-pair-id|\.ref\b/);
  assert.match(markup, /wx:elif="{{failed}}"/);
});


test('社区归属有疑问仍可联系家属，不在待办里发送或展示历史地点', async () => {
  const request = { ...row(earlier, refA), community_review: true };
  const next = { ...row(earlier, refA, true), community_review: true };
  const {page} = setup(batch(pair(7,[request])), reply(earlier,'help_acknowledged'), batch(pair(7,[next])));
  await page.onShow();
  assert.equal(page.data.openHelp[0].communityReview, true);
  assert.match(read('pages/pending/index.wxml'), /item\.communityReview[^\n]*社区归属待核对/);
  await page.onAck(tap(page.data.openHelp[0]));
  assert.equal(page.data.closable[0].communityReview, true);
});

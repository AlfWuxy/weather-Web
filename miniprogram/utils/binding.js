const { api } = require('./request');

const TOKEN_KEY = 'api_token';
let bindingVersion = 0;
let bindAttempt = 0;
let revoking = null;

function storedToken() {
  const token = wx.getStorageSync(TOKEN_KEY);
  return typeof token === 'string' ? token : '';
}

function boundToken() {
  return storedToken().trim();
}

function snapshot() {
  const token = boundToken();
  const version = bindingVersion;
  return { token, matches: () => version === bindingVersion && boundToken() === token };
}

function isUnauthorized(error) {
  return error && error.statusCode === 401;
}

async function bindToken(token, active = () => true) {
  const prior = snapshot();
  const attempt = ++bindAttempt;
  const current = () => active() && attempt === bindAttempt && prior.matches();
  try {
    await api({ method: 'GET', path: '/mp/api/v1/me', token });
  } catch (error) {
    if (current()) throw error;
    return false;
  }
  if (!current()) return false;
  wx.setStorageSync(TOKEN_KEY, token);
  bindingVersion++;
  return true;
}

function clearCurrentToken(token) {
  if (boundToken() !== token) return false;
  wx.removeStorageSync(TOKEN_KEY);
  bindingVersion++;
  return true;
}

async function revokeAccount(prior) {
  if (prior.token) {
    try {
      await api({ method: 'POST', path: '/mp/api/v1/token/revoke', token: prior.token });
    } catch (error) {
      if (!prior.matches()) return false;
      if (!isUnauthorized(error)) throw error;
    }
  }
  return prior.matches() && clearCurrentToken(prior.token);
}

function pendingRevocation() {
  return revoking && revoking.matches() ? revoking.result : null;
}

// 主动撤销属于绑定；正在重新显示的任一页面都应等待同一个服务端结果。
function revokeBinding() {
  const pending = pendingRevocation();
  if (pending) return pending;
  const account = snapshot();
  const current = { matches: account.matches, result: revokeAccount(account) };
  revoking = current;
  const release = () => { if (revoking === current) revoking = null; };
  current.result.then(release, release);
  return current.result;
}

function leavePage() {
  this._away = true;
  this._firstShow = false;
  this._request = null;
}

function trackWrite(page, owner, result) {
  const write = { owner };
  page._write = write;
  write.settled = result.then(() => true, () => false).finally(() => {
    if (page._write === write) page._write = null;
  });
  return result;
}

function openBindingPage() {
  wx.reLaunch({ url: '/pages/bind-token/index' });
}

function pendingWrite(page) {
  const write = page._write && page._write.owner.sameBinding() ? page._write.settled : null;
  const revoke = pendingRevocation();
  if (!revoke) return write;
  const settled = revoke.catch(() => false);
  return write ? Promise.all([write, settled]).then(([saved]) => saved) : settled;
}

function afterWrites(page, owner, action) {
  if (!owner.current()) return;
  const pending = pendingWrite(page);
  if (!pending) return action();
  page.setData({ busy: true, loading: true, loadError: false });
  return pending.then(() => {
    if (!owner.current()) {
      if (owner.active() && !boundToken()) openBindingPage();
      return;
    }
    page.setData({ busy: false, loading: false });
    return action();
  });
}

// 凭证只保存在逻辑层。页面隐藏、请求被替换或账号重新绑定时，旧回调失去页面所有权。
function beginRequest(reset) {
  if (this._away) return null;
  const account = snapshot();
  const owner = {
    token: account.token,
    sameBinding: account.matches,
    active: () => this._request === owner,
    current: () => Boolean(account.token) && this._request === owner && account.matches(),
    pendingWrite: () => pendingWrite(this),
    afterWrites: (action) => afterWrites(this, owner, action),
    run: (options, accept) => {
      const send = () => runProtected(this, owner, options, accept);
      if (options.method === 'GET') return owner.afterWrites(send);
      if (owner.current() && !pendingWrite(this)) return send();
    },
    revoke: async () => {
      const cleared = await revokeBinding();
      if (cleared && owner.active() && !boundToken()) openBindingPage();
    },
  };
  this._request = owner;
  if (reset) this.setData(reset);
  if (owner.token) return owner;
  openBindingPage();
  return null;
}

// 只有前台业务读写的 401 会结束当前绑定。候选验证、主动撤销和复制记录各自处理结果。
async function runProtected(page, owner, options, accept) {
  const read = options.method === 'GET';
  const flag = read ? 'loading' : 'busy';
  page.setData(read ? { loading: true, loadError: false } : { busy: true });
  try {
    const result = api({ ...options, token: owner.token });
    if (!read) trackWrite(page, owner, result);
    const data = await result;
    if (!owner.current()) return;
    await accept(data);
  } catch (error) {
    if (!owner.current()) return;
    const unauthorized = isUnauthorized(error);
    const state = { [flag]: false };
    if (read) state.loadError = true;
    if (unauthorized && 'ready' in page.data) state.ready = false;
    page.setData(state);
    if (unauthorized) {
      if (clearCurrentToken(owner.token)) openBindingPage();
    } else {
      wx.showToast({ title: read ? '加载失败' : '保存失败', icon: 'none' });
    }
    return;
  }
  if (owner.current()) page.setData({ [flag]: false });
}

function boundPage(definition) {
  return {
    ...definition,
    onLoad(options) {
      if (!definition.onLoad) return;
      definition.onLoad.call(this, options);
      // 详情页在拿到路由参数后开始加载，紧随其后的首次 onShow 共用这次请求。
      this._firstShow = true;
      return this.refresh();
    },
    onShow() {
      this._away = false;
      const reuse = this._firstShow && this._request && this._request.sameBinding();
      this._firstShow = false;
      if (!reuse) return this.refresh();
    },
    onHide: leavePage,
    onUnload: leavePage,
    beginRequest,
    currentRequest() {
      return this._request && this._request.current() ? this._request : null;
    },
    back() {
      if (this._away) return;
      leavePage.call(this);
      wx.navigateBack();
    },
  };
}

module.exports = { storedToken, boundToken, bindToken, clearCurrentToken, revokeBinding, pendingRevocation, boundPage, isUnauthorized };

const { bindToken, revokeBinding, pendingRevocation, storedToken, isUnauthorized } = require('../../utils/binding');

function leave() {
  this._away = true;
  this._action = null;
}

async function act(page, operation) {
  if (page._away || page.data.busy) return;
  const action = {};
  page._action = action;
  const active = () => page._action === action;
  page.setData({ busy: true });
  try {
    await operation(active);
  } finally {
    if (active()) page.setData({ busy: false });
  }
}

async function showClearResult(page, active, result) {
  try {
    if (await result && active() && !storedToken()) {
      page._saved = '';
      page.setData({ tokenInput: '' });
    }
  } catch (error) {
    if (active()) wx.showModal({ title: '尚未解除绑定', content: '服务端撤销未完成。请检查网络后重试，或在网页个人设置中撤销此凭证。', showCancel: false });
  }
}

Page({
  data: { tokenInput: '', busy: false },

  onLoad() {
    this._saved = storedToken();
    this.setData({ tokenInput: this._saved });
  },

  onShow() {
    if (this._away) {
      this._away = false;
      const saved = storedToken();
      const tokenInput = this.data.tokenInput === this._saved ? saved : this.data.tokenInput;
      this._saved = saved;
      this.setData({ busy: false, tokenInput });
    }
    const pending = pendingRevocation();
    if (pending) return act(this, (active) => showClearResult(this, active, pending));
  },

  onHide: leave,
  onUnload: leave,

  onInput(e) {
    if (!this.data.busy) this.setData({ tokenInput: (e.detail.value || '').trim() });
  },

  onClear() {
    return act(this, (active) => showClearResult(this, active, revokeBinding()));
  },

  onBind() {
    return act(this, async (active) => {
      const token = (this.data.tokenInput || '').trim();
      if (!token) {
        wx.showToast({ title: '请先输入 Token', icon: 'none' });
        return;
      }
      try {
        const saved = await bindToken(token, active);
        if (!active()) return;
        if (saved && storedToken() === token) wx.reLaunch({ url: '/pages/elders/index' });
        else wx.showToast({ title: '绑定状态已变化，请重试', icon: 'none' });
      } catch (error) {
        if (!active()) return;
        const title = isUnauthorized(error) ? '凭证无效或已过期' : '暂时无法验证，请重试';
        wx.showToast({ title, icon: 'none' });
      }
    });
  },
});

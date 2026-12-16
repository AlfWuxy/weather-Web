const { bindToken, revokeBinding, storedToken } = require('../../utils/binding');

Page({
  data: {
    tokenInput: '',
    busy: false,
  },

  onLoad() {
    const saved = storedToken();
    if (saved) {
      this.setData({ tokenInput: saved });
    }
  },

  onInput(e) {
    this.setData({ tokenInput: (e.detail.value || '').trim() });
  },

  async onClear() {
    if (this.data.busy) return;
    this.setData({ busy: true });
    try {
      if (await revokeBinding()) this.setData({ tokenInput: '' });
    } catch (error) {
      wx.showModal({ title: '尚未解除绑定', content: '服务端撤销未完成。请检查网络后重试，或在网页个人设置中撤销此凭证。', showCancel: false });
    } finally {
      this.setData({ busy: false });
    }
  },

  async onBind() {
    if (this.data.busy) return;
    const token = (this.data.tokenInput || '').trim();
    if (!token) {
      wx.showToast({ title: '请先输入 Token', icon: 'none' });
      return;
    }
    this.setData({ busy: true });
    try {
      await bindToken(token);
      wx.reLaunch({ url: '/pages/elders/index' });
    } catch (e) {
      wx.showToast({ title: '绑定失败：Token 无效', icon: 'none' });
    } finally {
      this.setData({ busy: false });
    }
  },
});

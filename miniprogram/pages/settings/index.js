const { boundPage } = require('../../utils/binding');

Page(boundPage({
  data: {
    loading: false, loadError: false, ready: false, busy: false, wxpusherUid: '', pushEnabled: false,
  },

  refresh() {
    return this.loadMe();
  },

  loadMe() {
    const request = this.beginRequest({ ready: false, busy: false, wxpusherUid: '', pushEnabled: false });
    if (!request) return;
    return request.run({ method: 'GET', path: '/mp/api/v1/me' }, (me) => {
      if (!me || typeof me.push_enabled !== 'boolean' ||
          (me.wxpusher_uid !== null && typeof me.wxpusher_uid !== 'string')) throw new Error('invalid_settings');
      this.setData({ wxpusherUid: me.wxpusher_uid || '', pushEnabled: me.push_enabled, ready: true });
    });
  },

  onUid(e) {
    if (this.data.ready && !this.data.busy && this.currentRequest()) this.setData({ wxpusherUid: (e.detail.value || '').trim() });
  },

  onToggle(e) {
    if (this.data.ready && !this.data.busy && this.currentRequest()) this.setData({ pushEnabled: !!e.detail.value });
  },

  onSave() {
    const request = this.currentRequest();
    if (!request || !this.data.ready || this.data.busy) return;
    return request.run({
      method: 'PATCH', path: '/mp/api/v1/me',
      data: { wxpusher_uid: this.data.wxpusherUid, push_enabled: this.data.pushEnabled },
    }, () => {
      wx.showToast({ title: '已保存', icon: 'success' });
      return this.loadMe();
    });
  },

  async logout() {
    const current = this.currentRequest();
    if (this.data.busy || (this._request && !current) || (current && current.pendingWrite())) return;
    const request = this.beginRequest({ busy: true, loading: false });
    if (!request) return;
    try {
      await request.revoke();
    } catch (error) {
      if (request.current()) {
        if (!this.data.ready) this.setData({ loadError: true });
        wx.showModal({ title: '尚未退出绑定', content: '服务端撤销未完成。请检查网络后重试，或在网页个人设置中撤销此凭证。', showCancel: false });
      }
    } finally {
      if (request.current()) this.setData({ busy: false });
    }
  },
}));

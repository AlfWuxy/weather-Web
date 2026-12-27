const { boundPage } = require('../../utils/binding');

function readSettings(settings) {
  if (!settings || typeof settings.push_enabled !== 'boolean' ||
      (settings.wxpusher_uid !== null && typeof settings.wxpusher_uid !== 'string')) {
    throw new Error('invalid_settings');
  }
  return { wxpusherUid: (settings.wxpusher_uid || '').trim(), pushEnabled: settings.push_enabled };
}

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
      const saved = readSettings(me);
      if (saved.pushEnabled && !saved.wxpusherUid) {
        // 历史设置缺少接收码时不能投递，仍允许用户补填或保存关闭状态。
        saved.pushEnabled = false;
        wx.showToast({ title: '原设置缺少接收码，请重新保存', icon: 'none' });
      }
      this.setData({ ...saved, ready: true });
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
    const submitted = { wxpusher_uid: this.data.wxpusherUid, push_enabled: this.data.pushEnabled };
    return request.run({
      method: 'PATCH', path: '/mp/api/v1/me', data: submitted,
    }, (result) => {
      const saved = readSettings(result);
      if (saved.pushEnabled && !saved.wxpusherUid) throw new Error('invalid_settings');
      this.setData(saved);
      if (submitted.push_enabled && !saved.pushEnabled) {
        wx.showToast({ title: saved.wxpusherUid ? '自动推送未开启' : '推送未开启，请填写接收码', icon: 'none' });
      } else if (!submitted.push_enabled && saved.pushEnabled) {
        wx.showToast({ title: '推送仍然开启，请核对设置', icon: 'none' });
      } else if (saved.wxpusherUid !== submitted.wxpusher_uid) {
        wx.showToast({ title: '接收码有变化，请核对', icon: 'none' });
      } else {
        wx.showToast({ title: '已保存', icon: 'success' });
      }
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
        wx.showModal({ title: '尚未解除绑定', content: '还不能确认绑定码是否已撤销。请联网后重试，或在网页“个人设置”里撤销绑定码。', showCancel: false });
      }
    } finally {
      if (request.current()) this.setData({ busy: false });
    }
  },
}));

const { boundToken, clearCurrentToken } = require('../../utils/binding');
const { api } = require('../../utils/request');

Page({
  requestId: 0,
  data: {
    elders: [],
    loading: false,
    page: 0,
    hasMore: false,
  },

  async onShow() {
    await this.loadElders();
  },

  onUnload() {
    this.requestId++;
  },

  async loadElders(reset = true) {
    if (!reset && this.data.loading) return;
    const requestId = ++this.requestId;
    const token = boundToken();
    // 重进列表时先清除旧天气；仅翻页时继续显示已加载的对象。
    const firstPage = reset || !token ? { elders: [], page: 0, hasMore: false } : {};
    this.setData({ ...firstPage, loading: Boolean(token) });
    if (!token) {
      wx.reLaunch({ url: '/pages/bind-token/index' });
      return;
    }
    try {
      const page = reset ? 1 : this.data.page + 1;
      const body = await api({ method: 'GET', path: `/mp/api/v1/elders?page=${page}`, token, includeMeta: true });
      if (this.requestId !== requestId) return;
      if (!body || !Array.isArray(body.data)) throw new Error('invalid_elders');
      const existing = this.data.elders;
      const seen = new Set(existing.map((item) => item.pair_id));
      this.setData({
        elders: existing.concat(body.data.filter((item) => !seen.has(item.pair_id))),
        page: body.page || page,
        hasMore: Boolean(body.has_more),
      });
    } catch (e) {
      if (this.requestId !== requestId) return;
      if (String(e && e.message) === 'unauthorized') {
        if (clearCurrentToken(token)) wx.reLaunch({ url: '/pages/bind-token/index' });
        return;
      }
      wx.showToast({ title: '加载失败', icon: 'none' });
    } finally {
      if (this.requestId === requestId) this.setData({ loading: false });
    }
  },

  async loadMore() {
    if (this.data.hasMore) await this.loadElders(false);
  },

  goAlerts(e) {
    const pairId = e.currentTarget.dataset.pairId;
    wx.navigateTo({ url: `/pages/alerts/index?pair_id=${pairId}` });
  },

  goTemplate(e) {
    const pairId = e.currentTarget.dataset.pairId;
    wx.navigateTo({ url: `/pages/template/index?pair_id=${pairId}` });
  },

  goEdit(e) {
    const pairId = e.currentTarget.dataset.pairId;
    wx.navigateTo({ url: `/pages/elder-edit/index?pair_id=${pairId}` });
  },

  goCreate() {
    wx.navigateTo({ url: '/pages/elder-edit/index?mode=create' });
  },

  goSettings() {
    wx.navigateTo({ url: '/pages/settings/index' });
  },
});


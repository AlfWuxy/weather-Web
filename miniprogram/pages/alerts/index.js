const { boundToken } = require('../../utils/binding');
const { api } = require('../../utils/request');

Page({
  requestId: 0,
  data: {
    pairId: null,
    loading: false,
    warnings: null,
    location: {},
    weather: {},
  },

  async onLoad(options) {
    const pairId = options.pair_id ? parseInt(options.pair_id, 10) : null;
    this.setData({ pairId });
    if (pairId) {
      await this.loadAlerts(pairId);
    }
  },

  onUnload() {
    this.requestId++;
  },

  async loadAlerts(pairId) {
    const requestId = ++this.requestId;
    const token = boundToken();
    this.setData({ loading: Boolean(token), warnings: null, location: {}, weather: {} });
    if (!token) {
      wx.reLaunch({ url: '/pages/bind-token/index' });
      return;
    }
    const data = await api({ method: 'GET', path: `/mp/api/v1/alerts?pair_id=${pairId}`, token }).catch(() => null);
    if (this.requestId !== requestId) return;
    if (!data) {
      this.setData({ loading: false });
      wx.showToast({ title: '加载失败', icon: 'none' });
      return;
    }
    this.setData({
      loading: false,
      warnings: Array.isArray(data.warnings) ? data.warnings : null,
      location: data.location || {},
      weather: data.weather || {},
    });
  },
});


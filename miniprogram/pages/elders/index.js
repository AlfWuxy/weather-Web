const { api } = require('../../utils/request');
const { refreshPendingBadge } = require('../../utils/pendingBadge');
const { clock, forecastView } = require('../alerts/snapshot');

Page({
  data: { elders: [], loading: false, page: 0, hasMore: false, forecast: null, failed: false },

  onShow() {
    return this.loadElders();
  },

  onHide() {
    this.clearList();
  },

  onUnload() {
    this.stop();
  },

  stop() {
    this.version = (this.version || 0) + 1;
    if (this.expiry) clearTimeout(this.expiry);
    this.sameBinding = null;
  },

  clearList() {
    this.stop();
    this.setData({ elders: [], loading: false, forecast: null, page: 0, hasMore: false });
  },

  getToken() {
    return (wx.getStorageSync('api_token') || '').trim();
  },

  async loadElders(reset = true) {
    if (this.data.loading) return;
    const token = this.getToken();
    if (!token) {
      this.clearList();
      wx.reLaunch({ url: '/pages/bind-token/index' });
      return;
    }
    // 分页间绑定发生变化时，不能把前一账号的家人拼到下一账号的结果中。
    if (!this.sameBinding || !this.sameBinding()) reset = true;
    if (reset) this.clearList();
    this.sameBinding = () => token === this.getToken();
    const version = this.version;
    this.setData({ loading: true, failed: false });
    const sent = Date.now();
    try {
      const page = reset ? 1 : this.data.page + 1;
      const body = await api({ method: 'GET', path: '/mp/api/v1/elders?view=summary&page=' + page, token, includeMeta: true });
      if (version !== this.version) return;
      if (this.getToken() !== token) return this.clearList();
      const rows = body.data;
      const existing = reset ? [] : this.data.elders;
      const seen = new Set(existing.map((item) => item.pair_id));
      // 一页只显示一份县级天气。家庭地址、病史等字段不进入展示数据。
      const fresh = rows.filter((item) => !seen.has(item.pair_id)).map((item) => ({
        pair_id: item.pair_id,
        name: (item.member && item.member.name) || '老人',
        relation: (item.member && item.member.relation) || '',
      }));
      const daily = rows[0] && rows[0].today;
      const now = daily && daily.weather_available && clock(body.served_at, sent);
      const forecast = now ? forecastView(daily, now()) : null;
      if (this.expiry) clearTimeout(this.expiry);
      if (forecast) this.expiry = setTimeout(() => {
        if (version === this.version) this.setData({ forecast: null });
      }, forecast.remaining);
      this.setData({
        elders: existing.concat(fresh), forecast,
        page: body.page || page,
        hasMore: Boolean(body.has_more),
      });
      if (reset) refreshPendingBadge();
    } catch (e) {
      if (version !== this.version) return;
      if (this.getToken() !== token) return this.clearList();
      if (String(e && e.message) === 'unauthorized') {
        this.clearList();
        wx.removeStorageSync('api_token');
        wx.reLaunch({ url: '/pages/bind-token/index' });
        return;
      }
      this.setData({ failed: true, forecast: null });
      wx.showToast({ title: '加载失败', icon: 'none' });
    } finally {
      if (version === this.version) this.setData({ loading: false });
    }
  },

  async loadMore() {
    if (this.data.hasMore && !this.data.loading) await this.loadElders(false);
  },

  retry() {
    return this.loadElders();
  },

  goAlerts(e) {
    const pairId = e.currentTarget.dataset.pairId;
    wx.navigateTo({ url: '/pages/alerts/index?pair_id=' + pairId });
  },

  goTemplate(e) {
    const pairId = e.currentTarget.dataset.pairId;
    wx.navigateTo({ url: '/pages/template/index?pair_id=' + pairId });
  },

  goEdit(e) {
    const pairId = e.currentTarget.dataset.pairId;
    wx.navigateTo({ url: '/pages/elder-edit/index?pair_id=' + pairId });
  },

  goCreate() {
    wx.navigateTo({ url: '/pages/elder-edit/index?mode=create' });
  },

  goSettings() {
    wx.navigateTo({ url: '/pages/settings/index' });
  },
});

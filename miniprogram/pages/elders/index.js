const { boundPage } = require('../../utils/binding');

Page(boundPage({
  data: {
    elders: [], loading: false, loadError: false, page: 0, hasMore: false,
  },

  refresh() {
    return this.loadElders();
  },

  loadElders(reset = true) {
    if (!reset && this.data.loading) return;
    // 只有同一绑定可以追加上一页的对象。
    const refresh = reset || !this.currentRequest();
    const request = this.beginRequest(refresh ? { elders: [], page: 0, hasMore: false } : null);
    if (!request) return;
    const page = refresh ? 1 : this.data.page + 1;
    return request.run({ method: 'GET', path: `/mp/api/v1/elders?page=${page}`, includeMeta: true }, (body) => {
      if (!body || !Array.isArray(body.data)) throw new Error('invalid_elders');
      const existing = this.data.elders;
      const seen = new Set(existing.map((item) => item.pair_id));
      this.setData({
        elders: existing.concat(body.data.filter((item) => !seen.has(item.pair_id))),
        page: body.page || page,
        hasMore: Boolean(body.has_more),
      });
    });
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
}));

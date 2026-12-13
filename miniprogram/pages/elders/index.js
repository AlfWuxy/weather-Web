const { api } = require('../../utils/request');
const { refreshPendingBadge } = require('../../utils/pendingBadge');
const { clock, forecastView, timestamp } = require('../alerts/snapshot');

// 列表接口只为核验通过的家人附上同一县点的日预报。卡片不保存家人资料。
function countyRevision(rows, window, prior) {
  let best = prior;
  for (const row of rows) {
    const daily = row.today;
    if (!daily || daily.weather_available !== true) continue;
    const view = forecastView(daily, window);
    if (!view || (daily.scope != null && daily.scope !== 'reference_point')
        || (daily.source != null && daily.source !== 'QWeather')
        || (daily.data_source != null && daily.data_source !== 'QWeather')) {
      // 数据声称可用却没通过核验，不能从其他页恢复旧版。
      return null;
    }
    const stamp = timestamp(daily.updated_at);
    const end = timestamp(daily.expires_at);
    if (!best || stamp > best.stamp) {
      best = { stamp, end, view, closed: false };
    } else if (stamp === best.stamp) {
      // 同刻不同温度属于冲突，同一版不能因为翻页延寿。
      const conflict = view.low !== best.view.low || view.high !== best.view.high || view.day !== best.view.day;
      best = { ...best, end: Math.min(best.end, end), closed: best.closed || conflict };
    }
  }
  return best;
}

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
    this.stopForecast();
    this.sameBinding = null;
  },

  stopForecast() {
    if (this.expiry != null) clearTimeout(this.expiry);
    this.expiry = null;
    this.revision = null;
  },

  recheckForecast() {
    const prior = this.revision;
    if (!prior || prior.closed) return;
    const elapsed = Date.now() - prior.received;
    if (elapsed < 0 || prior.latest + elapsed >= prior.end) {
      prior.closed = true;
      this.setData({ forecast: null });
    }
  },

  countyWeather(rows, served, sent) {
    const now = clock(served, sent);
    const window = now && now();
    const prior = this.revision;
    const received = Date.now();
    this.stopForecast();
    if (!window || (prior && received < prior.received)) return null;
    if (prior) window.latest = Math.max(window.latest, prior.latest + received - prior.received);
    const next = countyRevision(rows, window, prior);
    if (!next) return null;
    const revision = { ...next, received, latest: window.latest };
    this.revision = revision;
    const remaining = revision.end - revision.latest;
    if (revision.closed || remaining <= 0) {
      revision.closed = true;
      return null;
    }
    this.expiry = setTimeout(() => {
      if (this.revision !== revision) return;
      if (!this.sameBinding || !this.sameBinding()) return this.clearList();
      revision.closed = true;
      this.setData({ forecast: null });
    }, remaining);
    return { ...revision.view, remaining };
  },

  clearList() {
    this.stop();
    this.setData({ elders: [], loading: false, forecast: null, page: 0, hasMore: false });
  },

  getToken() {
    return (wx.getStorageSync('api_token') || '').trim();
  },

  async loadElders(reset = true) {
    const token = this.getToken();
    if (!token) {
      this.clearList();
      wx.reLaunch({ url: '/pages/bind-token/index' });
      return;
    }
    // 分页间绑定发生变化时，不能把前一账号的家人拼到下一账号的结果中。
    if (this.sameBinding && !this.sameBinding()) this.clearList();
    if (this.data.loading) return;
    if (!this.sameBinding) reset = true;
    if (reset) this.clearList();
    else this.recheckForecast();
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
      if (!Array.isArray(rows) || (body.page !== page && !(page === 1 && body.page === undefined))
          || (body.has_more != null && typeof body.has_more !== 'boolean')
          || rows.some(row => !row || !Number.isSafeInteger(row.pair_id) || row.pair_id <= 0)) {
        throw new Error('invalid_list');
      }
      const existing = reset ? [] : this.data.elders;
      const seen = new Set(existing.map((item) => item.pair_id));
      // 一页只显示一份县级天气。家庭地址、病史等字段不进入展示数据。
      const fresh = rows.filter(item => {
        if (seen.has(item.pair_id)) return false;
        seen.add(item.pair_id);
        return true;
      }).map((item) => ({
        pair_id: item.pair_id,
        name: (item.member && item.member.name) || '老人',
        relation: (item.member && item.member.relation) || '',
      }));
      const forecast = this.countyWeather(rows, body.served_at, sent);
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
      this.stopForecast();
      this.setData({ failed: true, forecast: null });
      wx.showToast({ title: '加载失败', icon: 'none' });
    } finally {
      if (version === this.version) this.setData({ loading: false });
    }
  },

  async loadMore() {
    if (this.data.hasMore) await this.loadElders(false);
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

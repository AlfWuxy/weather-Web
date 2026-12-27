const { api } = require('../../utils/request');
const { alertView, clock, pending, timestamp } = require('./snapshot');

function parsePairId(value) {
  const text = String(value || '');
  if (!/^[1-9]\d*$/.test(text)) return null;
  const pairId = Number(text);
  return Number.isSafeInteger(pairId) ? pairId : null;
}

function showInvalidPairAndReturn() {
  wx.showModal({
    title: '无法打开',
    content: '找不到这位老人，或者链接已失效，将返回老人列表。',
    showCancel: false,
    complete: () => wx.reLaunch({ url: '/pages/elders/index' }),
  });
}

Page({
  data: { pairId: '', loading: false, ...pending('正在查询预警') },

  getToken() {
    return (wx.getStorageSync('api_token') || '').trim();
  },

  onLoad(options) {
    const pairId = parsePairId(options && options.pair_id);
    if (!pairId) {
      this.setData(pending('找不到这位老人，请返回老人列表'));
      showInvalidPairAndReturn();
      return;
    }
    this.setData({ pairId });
    return this.refresh();
  },

  onShow() {
    if (this.hidden && this.data.pairId) {
      this.hidden = false;
      return this.refresh();
    }
  },

  onHide() {
    this.hidden = true;
    this.stop();
    this.setData({ ...pending('请重新查询预警'), loading: false });
  },

  onUnload() {
    this.hidden = true;
    this.stop();
  },

  stop() {
    this.requestNumber = (this.requestNumber || 0) + 1;
    clearTimeout(this.nextChange);
  },

  async refresh() {
    const pairId = this.data.pairId;
    if (this.hidden || !pairId) return;
    this.stop();
    const token = this.getToken();
    if (!token) {
      this.setData({ ...pending('请重新绑定'), loading: false });
      wx.reLaunch({ url: '/pages/bind-token/index' });
      return;
    }
    const requestNumber = this.requestNumber;
    const current = () => requestNumber === this.requestNumber && !this.hidden;
    this.setData({ ...pending('正在查询预警'), loading: true });
    const sent = Date.now();
    try {
      const body = await api({ method: 'GET', path: '/mp/api/v1/alerts?snapshot=v1&pair_id=' + pairId, token, includeMeta: true });
      if (!current()) return;
      const now = clock(body.served_at, sent);
      const served = timestamp(body.served_at);
      const draw = () => {
        if (!current()) return;
        if (token !== this.getToken()) {
          this.setData({ ...pending('绑定已变化，请重新查询'), loading: false });
          return;
        }
        const result = alertView(body.data, now && now());
        // 手动重查与定时重绘均不得恢复前一版已被撤销的内容。
        const checked = result.view.checked ? timestamp(body.data.checked_at) : null;
        if (served < this.lastServed || (checked !== null && checked < this.lastChecked)) {
          this.setData({ ...pending('返回了较早的记录，请重新查询'), loading: false });
          return;
        }
        // 查询失败时没有核验时间，仍应遵守服务器回复的先后次序。
        if (Number.isFinite(served)) this.lastServed = served;
        if (checked !== null) this.lastChecked = checked;
        // 署名中可能有重复字符串，每一行都原样保留，按序号稳定渲染。
        const attributions = result.view.attributions.map((text, position) => ({ text, position }));
        this.setData({ ...result.view, attributions, loading: false });
        if (Number.isFinite(result.remaining)) this.nextChange = setTimeout(draw, result.remaining);
      };
      draw();
    } catch (e) {
      if (!current()) return;
      const reason = String(e && e.message);
      const headline = reason === 'not_found' ? '这位老人已解除绑定，请返回老人列表' : '查询失败，暂时无法核实预警';
      this.setData({ ...pending(headline), loading: false });
      if (reason === 'not_found' && this.getToken() === token) showInvalidPairAndReturn();
      if (reason === 'unauthorized' && this.getToken() === token) {
        wx.removeStorageSync('api_token');
        wx.reLaunch({ url: '/pages/bind-token/index' });
      }
    }
  },
});

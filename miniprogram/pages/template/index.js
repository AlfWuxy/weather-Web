const { api } = require('../../utils/request');
const { clock, forecastView } = require('../alerts/snapshot');

function buildMessage(relation, forecast) {
  let greeting = '';
  if (['母亲', '妈妈', '妈'].includes(relation)) greeting = '妈，';
  if (['父亲', '爸爸', '爸'].includes(relation)) greeting = '爸，';
  const lines = [greeting + '今天有安排出门吗？'];
  if (forecast) {
    lines.push(forecast.day + ' 都昌县参考点预报，最低 ' + forecast.low + '°C，最高 ' + forecast.high + '°C。');
    if (forecast.heat) lines.push('可能有很热的时段，我们看看能不能错开。');
    if (forecast.cold) lines.push('早晚可能比较冷，出门注意保暖和路面。');
    lines.push('QWeather · 北京时间 ' + forecast.updated + ' 更新');
  } else {
    lines.push('今天的高低温还没核实。');
  }
  lines.push('出门前我们再看一下当地预警和回程天气。需要我接送或帮忙代办吗？');
  return lines.join('\n');
}

Page({
  data: { pairId: null, loading: false, elderName: '', message: '', forecast: null, failed: false },

  getToken() {
    return (wx.getStorageSync('api_token') || '').trim();
  },

  onLoad(options) {
    const raw = (options && options.pair_id) || '';
    const pairId = Number(raw);
    if (!/^[1-9][0-9]*$/.test(raw) || !Number.isSafeInteger(pairId)) {
      this.setData({ failed: true });
      return;
    }
    this.setData({ pairId });
    return this.loadTemplate(pairId);
  },

  onShow() {
    if (this.hidden && this.data.pairId) {
      this.hidden = false;
      return this.loadTemplate(this.data.pairId);
    }
  },

  onHide() {
    this.hidden = true;
    this.stop();
    this.setData({ message: '', forecast: null, elderName: '' });
  },

  onUnload() {
    this.hidden = true;
    this.stop();
  },

  stop() {
    if (this.expiry) clearTimeout(this.expiry);
    this.version = (this.version || 0) + 1;
    this.copyAllowed = null;
  },

  async loadTemplate(pairId) {
    this.stop();
    const token = this.getToken();
    if (!token) {
      this.setData({ loading: false, failed: true, message: '', forecast: null, elderName: '' });
      wx.reLaunch({ url: '/pages/bind-token/index' });
      return;
    }
    this.setData({ loading: true, failed: false, message: '', forecast: null, elderName: '' });
    const version = this.version;
    const sent = Date.now();
    try {
      const body = await api({ method: 'GET', path: '/mp/api/v1/elders?pair_id=' + pairId, token, includeMeta: true });
      if (version !== this.version) return;
      const item = body.data.find((x) => x.pair_id === pairId);
      if (!item || token !== this.getToken()) throw new Error('not_found');
      const elderName = (item.member && item.member.name) || '';
      const relation = (item.member && item.member.relation) || '';
      const daily = item.today;
      const now = daily && daily.weather_available && clock(body.served_at, sent);
      const forecast = now ? forecastView(daily, now()) : null;
      const message = buildMessage(relation, forecast);
      this.setData({ message, elderName, forecast });
      this.copyAllowed = () => token === this.getToken() && (!this.data.forecast || !!forecastView(daily, now()));
      if (forecast) {
        this.expiry = setTimeout(() => {
          if (version === this.version) this.setData({ forecast: null, message: buildMessage(relation, null) });
        }, forecast.remaining);
      }
    } catch (e) {
      if (version !== this.version) return;
      this.setData({ failed: true });
      if (String(e && e.message) === 'unauthorized' && token === this.getToken()) {
        wx.removeStorageSync('api_token');
        wx.reLaunch({ url: '/pages/bind-token/index' });
      }
    } finally {
      if (version === this.version) this.setData({ loading: false });
    }
  },

  async copyMessage() {
    const token = this.getToken();
    const message = this.data.message || '';
    if (!message || !this.copyAllowed) return;
    // 后台停留或系统延迟计时器时，复制前再检查一次日期与有效期。
    if (!this.copyAllowed()) {
      wx.showToast({ title: '请核对最新内容再复制', icon: 'none' });
      return this.loadTemplate(this.data.pairId);
    }
    const version = this.version;
    const forecast = this.data.forecast;
    const alertKind = ['heat', 'cold'].filter(code => forecast && forecast[code]).join('_');
    try {
      await new Promise((resolve, reject) => {
        wx.setClipboardData({ data: message, success: resolve, fail: reject });
      });
      if (version !== this.version || token !== this.getToken()) return;
      wx.showToast({ title: '已复制', icon: 'success' });
      // 只保留已有事件和封闭的温度标记，记录中不含话术正文。
      api({
        method: 'POST',
        path: '/mp/api/v1/events',
        token,
        data: {
          event_type: 'template_copy',
          pair_id: this.data.pairId,
          meta: { alert_kind: alertKind },
        },
      }).catch(() => {});
    } catch (e) {
      wx.showToast({ title: '复制失败', icon: 'none' });
    }
  },

  back() {
    wx.navigateBack();
  },
});


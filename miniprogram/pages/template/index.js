const { api } = require('../../utils/request');
const { clock, forecastView } = require('../alerts/snapshot');

function buildMessage(relation, forecast) {
  let greeting = '您，';
  if (['母亲', '妈妈', '妈'].includes(relation)) greeting = '妈，';
  if (['父亲', '爸爸', '爸'].includes(relation)) greeting = '爸，';
  const lines = ['【天气行动提醒】', greeting + '今天有安排出门吗？'];
  if (forecast) {
    lines.push(forecast.day + ' 都昌县参考点预报，最低 ' + forecast.low + '°C，最高 ' + forecast.high + '°C。');
    if (forecast.heat) lines.push('可能有很热的时段，我们看看能不能错开。');
    if (forecast.cold) lines.push('【低温提醒】早晚可能比较冷，出门注意保暖和路面。');
    lines.push('数据来源：QWeather · 北京时间 ' + forecast.updated + ' 更新');
  } else {
    lines.push('今天的高低温还没核实。');
  }
  lines.push('出门前我们再看一下当地预警和回程天气。需要我接送或帮忙代办吗？');
  lines.push('如有明显不适，请及时寻求帮助。');
  return lines.join('\n');
}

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
  data: { pairId: null, loading: false, elderName: '', message: '', forecast: null, failed: false },

  getToken() {
    return (wx.getStorageSync('api_token') || '').trim();
  },

  onLoad(options) {
    const pairId = parsePairId(options && options.pair_id);
    if (!pairId) {
      this.setData({ failed: true });
      showInvalidPairAndReturn();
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
      const body = await api({ method: 'GET', path: '/mp/api/v1/elders?view=summary&pair_id=' + pairId, token, includeMeta: true });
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
      if (String(e && e.message) === 'not_found' && token === this.getToken()) showInvalidPairAndReturn();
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
    const alertKind = forecast ? ['heat', 'cold'].filter(code => forecast[code]).join('_') : 'unavailable';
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
          meta: {
            script_version: 'v2', messenger_role: 'unknown', channel: 'clipboard', scenario: alertKind || 'routine',
          },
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

const { boundPage } = require('../../utils/binding');
const { api } = require('../../utils/request');

const emptyTemplate = {
  message: '',
  locationText: '',
  elderName: '',
  relation: '',
  tmax: null,
  tmin: null,
  trigger: '',
};

function buildMessage({ trigger, relation, tmax, tmin }) {
  const mom = ['母亲', '妈妈', '妈'].includes(relation);
  const dad = ['父亲', '爸爸', '爸'].includes(relation);
  const greeting = mom || dad
    ? (mom ? '妈' : '爸') + '，今天要出门吗？走之前咱们再看看天气。'
    : '您今天打算出门吗？出门前，咱们再看看当地的天气和预警。';
  const lines = ['【天气行动提醒】', greeting];
  if (trigger === 'heat') {
    lines.push('【高温提醒】今天最高约 ' + tmax + '°C，咱们尽量错开最热的时候。');
  } else if (trigger === 'cold') {
    lines.push('【低温提醒】今天最低约 ' + tmin + '°C，出门注意保暖，路滑慢点走。');
  } else {
    lines.push('今天最低约 ' + tmin + '°C，最高约 ' + tmax + '°C。');
  }
  // 提醒会进入系统剪贴板，避免把姓名和具体住址带入聊天。
  lines.push('数据来源：QWeather。出门前记得看看回程天气和当地预警。');
  lines.push('如有明显不适，请及时寻求帮助。', '要我帮忙就给我打电话。');
  return lines.join('\n');
}

Page(boundPage({
  data: { pairId: null, loading: false, loadError: false, ...emptyTemplate },

  onLoad(options) {
    this.setData({ pairId: options.pair_id ? parseInt(options.pair_id, 10) : null });
  },

  refresh() {
    if (this.data.pairId) return this.loadTemplate(this.data.pairId);
    this.setData({ loadError: true });
  },

  loadTemplate(pairId) {
    const request = this.beginRequest(emptyTemplate);
    if (!request) return;
    return request.run({ method: 'GET', path: `/mp/api/v1/elders?pair_id=${pairId}` }, (elders) => {
      const item = Array.isArray(elders) && elders.find((row) => row.pair_id === pairId);
      if (!item) throw new Error('not_found');
      const member = item.member || {};
      const template = {
        elderName: member.name || '', relation: member.relation || '',
        locationText: item.location_query || item.community_code || '',
      };
      const today = item.today;
      if (today && today.weather_available === true && !today.is_mock &&
          Number.isFinite(today.temperature_min) && Number.isFinite(today.temperature_max) &&
          today.temperature_min <= today.temperature_max && [null, 'heat', 'cold'].includes(today.trigger)) {
        template.tmax = today.temperature_max;
        template.tmin = today.temperature_min;
        template.trigger = today.trigger || '';
        template.message = buildMessage(template);
      }
      this.setData(template);
    });
  },

  async copyMessage() {
    const request = this.currentRequest();
    const { message, loading, pairId, trigger } = this.data;
    if (!request || loading || !message) return;
    try {
      await new Promise((resolve, reject) => wx.setClipboardData({ data: message, success: resolve, fail: reject }));
      if (!request.current()) return;
      wx.showToast({ title: '已复制，请到微信里发给家人', icon: 'none' });
      // 记录失败不改变已经完成的本机复制。
      api({
        method: 'POST', path: '/mp/api/v1/events', token: request.token,
        data: { event_type: 'template_copy', pair_id: pairId, meta: { trigger } },
      }).catch(() => {});
    } catch (error) {
      if (request.current()) wx.showToast({ title: '没复制成功，请长按上面的文字复制', icon: 'none' });
    }
  },
}));

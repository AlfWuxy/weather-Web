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

function buildMessage({ trigger, elderName, relation, locationText, tmax, tmin }) {
  let address = '你';
  if (relation === '母亲' || relation === '妈妈' || relation === '妈') address = '妈';
  else if (relation === '父亲' || relation === '爸爸' || relation === '爸') address = '爸';
  else if (elderName) address = elderName;

  if (trigger === 'cold') {
    let line1 = `【寒潮提醒】${address}，我看到你那边今天可能比较冷`;
    if (tmin != null) line1 += `（最低约 ${tmin}°C）`;
    line1 += '。';
    return [
      line1,
      '建议：尽量少出门，外出注意保暖防滑；室内注意保暖，别受凉。',
      `地点：${locationText || '-'}`,
      '说明：这是行动提醒，不提供医疗诊断/治疗建议；如明显不适请及时就医。',
    ].join('\n');
  }
  if (trigger === 'heat') {
    let line1 = `【高温提醒】${address}，我看到你那边今天可能会很热`;
    if (tmax != null) line1 += `（最高约 ${tmax}°C）`;
    line1 += '。';
    return [
      line1,
      '建议：避开中午外出，多喝水；室内开风扇/空调或找阴凉处休息。',
      `地点：${locationText || '-'}`,
      '说明：这是行动提醒，不提供医疗诊断/治疗建议；如明显不适请及时就医。',
    ].join('\n');
  }
  return [
    `【日常提醒】${address}，我这边看看你那边天气有变化，注意劳逸结合，出门记得带水/外套。`,
    `地点：${locationText || '-'}`,
    '说明：这是行动提醒，不提供医疗诊断/治疗建议；如明显不适请及时就医。',
  ].join('\n');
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
      if (today && today.weather_available === true && !today.is_mock) {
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
      wx.showToast({ title: '已复制', icon: 'success' });
      // 记录失败不改变已经完成的本机复制。
      api({
        method: 'POST', path: '/mp/api/v1/events', token: request.token,
        data: { event_type: 'template_copy', pair_id: pairId, meta: { trigger } },
      }).catch(() => {});
    } catch (error) {
      if (request.current()) wx.showToast({ title: '复制失败', icon: 'none' });
    }
  },
}));

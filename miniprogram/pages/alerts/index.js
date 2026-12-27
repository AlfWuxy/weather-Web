const { boundPage } = require('../../utils/binding');

// 只转换带明确时区的时间。发布时间不能代替预警起始时间。
function alertClock(value) {
  if (typeof value !== 'string') return null;
  const parts = /^(\d{4})-(\d{2})-(\d{2})T([01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/.exec(value);
  if (!parts) return null;
  const parsed = Date.parse(value);
  const day = new Date(Date.UTC(+parts[1], +parts[2] - 1, +parts[3]));
  if (!Number.isFinite(parsed) || day.toISOString().slice(0, 10) !== value.slice(0, 10)) return null;
  const local = new Date(parsed + 8 * 3600000);
  const text = local.getUTCFullYear() + '年' + (local.getUTCMonth() + 1) + '月' +
    local.getUTCDate() + '日 ' + local.toISOString().slice(11, 16);
  return { parsed, text };
}

function alertView(item) {
  if (!item || typeof item !== 'object' || Array.isArray(item)) throw new Error('invalid_alert');
  const source = item.raw || {};
  const start = alertClock(source.startTime || source.start || (!source.pubTime && item.start_time));
  const end = alertClock(item.end_time);
  const onset = alertClock(item.onset || source.onset);
  let validity = '预警有效期还没核实，请查看当地最新发布。';
  if (start && end && start.parsed < end.parsed) {
    validity = '预警有效期 ' + start.text + ' 至 ' + end.text + '（北京时间）';
  } else if (!start && end) {
    validity = '预警有效至 ' + end.text + '（北京时间），开始时间待核实。';
  } else if (start && !end) {
    validity = '预警从 ' + start.text + '（北京时间）起生效，结束时间待核实。';
  }
  return {
    title: item.title || '', text: item.text || '', type: item.type || '', level: item.level || '',
    validity, onsetText: onset ? onset.text + '（北京时间）' : '',
  };
}

Page(boundPage({
  data: {
    pairId: null, loading: false, loadError: false, warnings: null, location: {}, weather: {},
  },

  onLoad(options) {
    this.setData({ pairId: options.pair_id ? parseInt(options.pair_id, 10) : null });
  },

  refresh() {
    if (this.data.pairId) return this.loadAlerts(this.data.pairId);
    this.setData({ loadError: true });
  },

  loadAlerts(pairId) {
    const request = this.beginRequest({ warnings: null, location: {}, weather: {} });
    if (!request) return;
    return request.run({ method: 'GET', path: `/mp/api/v1/alerts?pair_id=${pairId}` }, (data) => {
      if (!data || !Array.isArray(data.warnings)) throw new Error('invalid_alerts');
      this.setData({ warnings: data.warnings.map(alertView), location: data.location || {}, weather: data.weather || {} });
    });
  },
}));

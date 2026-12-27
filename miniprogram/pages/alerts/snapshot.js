// 只读服务端已核实的参考点快照。使用 UTC 解析，显示统一换成北京时间。
const HOUR = 3600000;
const DAY = 24 * HOUR;

function timestamp(value) {
  const match = typeof value === 'string'
    && /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(?:Z|\+00:00)$/.exec(value);
  if (!match) return NaN;
  const iso = match[1] + '.' + ((match[2] || '') + '000').slice(0, 3) + 'Z';
  const ms = Date.parse(iso);
  return Number.isFinite(ms) && new Date(ms).toISOString() === iso ? ms : NaN;
}

function local(ms) {
  return new Date(ms + 8 * HOUR).toISOString().slice(0, 19).replace('T', ' ');
}

// 从发出请求到收到回复存在传输时间。按较早时刻认定生效，按较晚时刻停止展示。
function clock(servedAt, requestedAt) {
  const server = timestamp(servedAt);
  const received = Date.now();
  if (!Number.isFinite(server) || received < requestedAt) return null;
  return () => {
    const now = Date.now();
    if (now < received) return null;
    return { earliest: server + (now - received), latest: Math.max(now, server + (now - requestedAt)) };
  };
}

function forecastView(data, window) {
  if (!window || !data || data.weather_available !== true || data.is_mock !== false) return null;
  const low = data.temperature_min;
  const high = data.temperature_max;
  const updated = timestamp(data.updated_at);
  const expires = timestamp(data.expires_at);
  const midnight = Math.floor((window.latest + 8 * HOUR) / DAY + 1) * DAY - 8 * HOUR;
  if (![low, high, updated, expires].every(Number.isFinite) || low < -90 || high > 65 || low > high
      || data.forecast_date !== local(window.latest).slice(0, 10)
      || updated > window.earliest || expires <= window.latest
      || expires > midnight || expires > updated + 12 * HOUR) return null;
  // 当日出行参考线。连续高温日由其他规则计算。
  return {
    low, high, heat: high >= 35, cold: low <= 5,
    day: data.forecast_date, updated: local(updated), remaining: expires - window.latest,
  };
}

function pending(headline) {
  return {
    status: 'unavailable', headline, checked: '', expires: '', active: [], upcoming: [],
    changes: [], attributions: [], forecast: null,
  };
}

function alertView(data, window) {
  const unverified = '暂时无法核实预警';
  const stale = '预警查询已过时，请重新查询';
  const view = pending(unverified);
  let remaining = Infinity;
  if (data && data.scope === 'out_of_scope') {
    return { view: pending('地点未核对，请查看家人所在地的预警'), remaining };
  }
  if (!data || !window || !data.location || data.location.query !== '都昌县参考点') return { view, remaining };

  view.forecast = forecastView(data.weather, window);
  if (view.forecast) remaining = view.forecast.remaining;
  if (!Array.isArray(data.attributions)
      || data.attributions.some(text => typeof text !== 'string' || !text.trim())) return { view, remaining };
  view.attributions = data.attributions;
  if (!['active', 'empty', 'ended'].includes(data.status)) return { view, remaining };

  const checked = timestamp(data.checked_at);
  const expires = timestamp(data.expires_at);
  if (!(checked <= window.earliest && expires > checked && expires - checked <= HOUR / 3)) {
    return { view, remaining };
  }
  if (expires <= window.latest) return { view: { ...view, headline: stale }, remaining };
  remaining = Math.min(remaining, expires - window.latest);

  if (!Array.isArray(data.warnings) || !Array.isArray(data.changes)
      || (data.status === 'active') !== Boolean(data.warnings.length)
      || (data.status === 'empty' && data.changes.length)) return { view, remaining };

  const active = [], upcoming = [], changes = [];
  for (const [rows, cancelled] of [[data.warnings, false], [data.changes, true]]) {
    for (const row of rows) {
      if (!row || !row.id || !row.title || !row.type || typeof row.sender !== 'string'
          || (cancelled ? row.message_type !== 'cancel' || row.phase !== 'cancelled'
            : !['alert', 'update'].includes(row.message_type) || !['upcoming', 'active'].includes(row.phase))) {
        return { view, remaining };
      }
      const issued = timestamp(row.issued_time);
      const start = timestamp(row.start_time);
      const end = timestamp(row.end_time);
      const onset = timestamp(row.onset_time);
      // 撤销要到生效时刻才能出现。遇到相互矛盾的快照须重新查询，不能提示已解除。
      if (!(issued <= checked && end > start) || (cancelled && start > window.earliest)
          || (row.onset_time && !Number.isFinite(onset))) {
        return { view, remaining };
      }
      if (end <= window.latest) continue;
      remaining = Math.min(remaining, end - window.latest);
      const item = {
        id: row.id, type: row.type, title: row.title, sender: row.sender, level: row.level,
        text: row.text, instruction: row.instruction, revised: row.message_type === 'update',
        issued: local(issued), start: local(start), end: local(end),
        onset: Number.isFinite(onset) ? local(onset) : '',
      };
      if (cancelled) changes.push(item);
      else if (start > window.earliest) {
        upcoming.push(item);
        remaining = Math.min(remaining, start - window.earliest);
      } else active.push(item);
    }
  }

  let headline = '本次查询未返回预警';
  if (active.length) headline = '有 ' + active.length + ' 条预警正在生效';
  else if (upcoming.length) headline = '预警已发布，尚未生效';
  else if (changes.length) headline = '收到预警撤销通知';
  else if (data.status !== 'empty') headline = '上次发布的预警已结束';
  return {
    view: { ...view, status: active.length || upcoming.length ? 'active' : data.status === 'empty' ? 'empty' : 'ended',
      headline, checked: local(checked), expires: local(expires), active, upcoming, changes },
    remaining,
  };
}

module.exports = { alertView, clock, forecastView, pending, timestamp };

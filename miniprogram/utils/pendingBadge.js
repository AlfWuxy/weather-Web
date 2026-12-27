const { api, isUnauthorizedError } = require('./request');

const PENDING_TAB_INDEX = 1;
let requestId = 0;
const FIELDS = ['delivered', 'seen', 'understood', 'self_reported', 'help_requested',
  'help_acknowledged', 'caregiver_verified', 'closed'];

function validDay(day) {
  if (typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return false;
  const [year, month, date] = day.split('-').map(Number);
  return new Date(Date.UTC(year, month - 1, date)).toISOString().slice(0, 10) === day;
}

function checkedPending(data) {
  // 缺少跨日列表和日期的旧响应不能推断为“没有求助”。
  function requireField(ok) {
    if (!ok) throw new Error('pending_unavailable');
  }
  requireField(data && validDay(data.business_day) && Array.isArray(data.pairs));
  const ids = new Set();
  const refs = new Set();
  data.pairs.forEach(pair => {
    requireField(pair && Number.isSafeInteger(pair.pair_id) && pair.pair_id > 0 && !ids.has(pair.pair_id));
    ids.add(pair.pair_id);
    requireField(typeof pair.elder_label === 'string' && Array.isArray(pair.pending_help));
    const today = pair.today;
    requireField(today && FIELDS.every(key => typeof today[key] === 'boolean'));
    requireField(!today.help_acknowledged || today.help_requested);
    requireField(!today.closed || (today.help_requested ? today.help_acknowledged : today.caregiver_verified));
    const dates = new Set();
    pair.pending_help.forEach(item => {
      requireField(item && validDay(item.date) && item.date <= data.business_day && !dates.has(item.date));
      requireField(typeof item.ref === 'string' && /^[0-9a-f]{32}$/.test(item.ref) && !refs.has(item.ref));
      requireField(item.help_requested === true && item.closed === false &&
        typeof item.help_acknowledged === 'boolean' && typeof item.caregiver_verified === 'boolean');
      requireField(item.community_review === undefined || typeof item.community_review === 'boolean');
      if (item.date === data.business_day) {
        requireField(item.help_acknowledged === today.help_acknowledged &&
          item.caregiver_verified === today.caregiver_verified);
      }
      dates.add(item.date);
      refs.add(item.ref);
    });
    requireField(dates.has(data.business_day) === (today.help_requested && !today.closed));
    requireField(Array.isArray(pair.unverified_help_days));
    pair.unverified_help_days.forEach(date => {
      requireField(validDay(date) && date <= data.business_day && !dates.has(date));
      requireField(date !== data.business_day || !today.help_requested);
      dates.add(date);
    });
  });
  return data;
}

function countOpenHelp(pairs) {
  // 一次求助只记一次。收到但尚未处理完的求助也留在角标内。
  return pairs.reduce((count, pair) => count + pair.pending_help.length, 0);
}

function applyBadge(count, pendingReview = false) {
  if (count === null || count > 0 || pendingReview) {
    wx.setTabBarBadge({
      index: PENDING_TAB_INDEX,
      text: count === null || !count ? '?' : (count > 99 ? '99+' : String(count) + (pendingReview ? '+' : '')),
      fail() {},
    });
    return;
  }
  wx.removeTabBarBadge({
    index: PENDING_TAB_INDEX,
    fail() {},
  });
}

async function refreshPendingBadge(knownData) {
  const id = ++requestId;
  const token = (wx.getStorageSync('api_token') || '').trim();
  if (!token) {
    applyBadge(0);
    return 0;
  }
  try {
    const data = knownData === undefined ? await api({ method: 'GET', path: '/mp/api/v1/pending', token }) : knownData;
    if (id !== requestId) return null;
    if (token !== (wx.getStorageSync('api_token') || '').trim()) {
      applyBadge(0);
      return null;
    }
    const count = countOpenHelp(checkedPending(data).pairs);
    applyBadge(count, data.pairs.some(pair => pair.unverified_help_days.length > 0));
    return count;
  } catch (e) {
    if (id === requestId) {
      applyBadge(isUnauthorizedError(e) || token !== (wx.getStorageSync('api_token') || '').trim() ? 0 : null);
    }
    return null;
  }
}

module.exports = { refreshPendingBadge, checkedPending, countOpenHelp, PENDING_TAB_INDEX };

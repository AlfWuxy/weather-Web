const { api, isUnauthorizedError } = require('../../utils/request');
const { checkedPending, refreshPendingBadge } = require('../../utils/pendingBadge');

const MESSENGER_ROLES = [
  { id: '', label: '请选择转告人' },
  { id: 'child', label: '子女' },
  { id: 'grandchild', label: '孙辈' },
  { id: 'spouse', label: '配偶' },
  { id: 'neighbor', label: '邻居' },
  { id: 'village_cadre', label: '村干部' },
  { id: 'village_doctor', label: '村医' },
  { id: 'self', label: '本人' },
];

const CHANNELS = [
  { id: '', label: '请选择渠道' },
  { id: 'wechat_text', label: '微信文字' },
  { id: 'wechat_voice', label: '微信语音' },
  { id: 'phone_call', label: '电话' },
  { id: 'in_person', label: '当面' },
];

const emptyGroups = () => ({ openHelp: [], toVerify: [], closable: [], missing: [] });

function actionErrorMessage(error) {
  if (!error) return '操作失败';
  if (error.code === 'invalid_transition') return '状态已变化，请重新核对';
  if (error.code === 'forbidden') return '无权执行该操作';
  if (error.code === 'not_found') return '这位老人已解除绑定或不存在';
  if (error.kind === 'network') return '网络中断，请核对最新状态';
  return '未能确认，请检查最新状态';
}

function currentSteps(today) {
  return [
    ['delivered', '已转告'], ['seen', '已查看'], ['understood', '已看懂'],
    ['self_reported', '老人回应'], ['caregiver_verified', '家属已核实'],
  ].filter(([code]) => today[code]).map(([, text]) => text).join(' · ');
}

function groupPairs({ pairs, business_day: day }, version, actions) {
  const grouped = emptyGroups();
  pairs.forEach((pair, index) => {
    const today = pair.today;
    // 同一人可以同时有昨晚和今天两条求助。每次刷新重建按钮对应关系。
    function add(group, round, description, mayVerify = false) {
      const date = round ? round.date : day;
      const key = 'r' + version + '-' + actions.size;
      const current = date === day;
      grouped[group].push({
        key, current, date, description, mayVerify, help: !!round, group,
        communityReview: !!round && round.community_review === true,
        displayLabel: pair.elder_label || '请先核对家人',
        position: index + 1,
        steps: current ? currentSteps(today) : '',
      });
      actions.set(key, {
        group, date, current, mayVerify, pairId: pair.pair_id,
        ref: round ? round.ref : '',
      });
    }
    pair.pending_help.forEach(round => {
      if (!round.help_acknowledged) {
        add('openHelp', round, '等待确认收到');
      } else {
        const canVerify = round.date === day && today.self_reported && !round.caregiver_verified;
        add('closable', round, '已确认收到求助，处理完点“已处理完”', canVerify);
      }
    });
    pair.unverified_help_days.forEach(date => {
      grouped.missing.push({
        key: 'm' + index + '-' + date, date,
        displayLabel: pair.elder_label || '请先核对家人', position: index + 1,
      });
    });
    if (!today.help_requested && !today.closed && !pair.unverified_help_days.includes(day)) {
      if (today.caregiver_verified) add('closable', null, '今天的行动已核实');
      else if (today.self_reported) add('toVerify', null, '老人已回应，请先联系核实');
    }
  });
  grouped.openHelp.sort((a, b) => a.date.localeCompare(b.date));
  grouped.closable.sort((a, b) => a.date.localeCompare(b.date));
  return grouped;
}

Page({
  data: {
    loading: true,
    failed: false,
    businessDay: '',
    busy: false,
    openHelp: [],
    toVerify: [],
    closable: [],
    missing: [],
    pickerVisible: false,
    pendingKey: '',
    roleIndex: 0,
    channelIndex: 0,
    roleLabels: MESSENGER_ROLES.map((item) => item.label),
    channelLabels: CHANNELS.map((item) => item.label),
  },

  getToken() {
    return (wx.getStorageSync('api_token') || '').trim();
  },

  onShow() {
    return this.loadPending();
  },

  clearPending() {
    this.version = (this.version || 0) + 1;
    this.sameBinding = null;
    this.actions = new Map();
    this.setData({
      ...emptyGroups(), loading: true, busy: false, failed: false,
      businessDay: '', pickerVisible: false, pendingKey: '',
    });
  },

  onHide() {
    this.clearPending();
  },

  onUnload() {
    this.clearPending();
  },

  onPullDownRefresh() {
    if (this.data.busy) return wx.stopPullDownRefresh();
    return this.loadPending().finally(() => wx.stopPullDownRefresh());
  },

  async loadPending() {
    this.clearPending();
    const version = this.version;
    const token = this.getToken();
    if (!token) {
      wx.reLaunch({ url: '/pages/bind-token/index' });
      return;
    }
    this.sameBinding = () => this.getToken() === token;
    try {
      const data = await api({ method: 'GET', path: '/mp/api/v1/pending', token });
      if (version !== this.version) return;
      if (!this.sameBinding()) return this.invalidate();
      const grouped = groupPairs(checkedPending(data), version, this.actions);
      this.setData({ ...grouped, businessDay: data.business_day, loading: false });
      await refreshPendingBadge(data);
    } catch (e) {
      if (version !== this.version) return;
      this.invalidate();
      if (!isUnauthorizedError(e)) refreshPendingBadge(null);
    }
  },

  invalidate() {
    this.clearPending();
    this.setData({ failed: true, loading: false });
  },

  currentAction(key) {
    if (this.data.loading || this.data.busy || this.data.failed) return null;
    if (!this.sameBinding || !this.sameBinding()) {
      this.invalidate();
      return null;
    }
    return this.actions.get(key) || null;
  },

  checkMember(e) {
    const entry = this.currentAction(e.currentTarget.dataset.key);
    if (entry) wx.navigateTo({ url: '/pages/elder-edit/index?pair_id=' + entry.pairId });
  },

  onRoleChange(e) {
    this.setData({ roleIndex: Number(e.detail.value) || 0 });
  },

  onChannelChange(e) {
    this.setData({ channelIndex: Number(e.detail.value) || 0 });
  },

  openDeliver(e) {
    const key = e.currentTarget.dataset.key;
    const entry = this.currentAction(key);
    if (!entry || !entry.current) return;
    // 家人和转告渠道可能每次不同，不沿用上一次的选项。
    this.setData({ pickerVisible: true, pendingKey: key, roleIndex: 0, channelIndex: 0 });
  },

  closePicker() {
    this.setData({ pickerVisible: false, pendingKey: '' });
  },

  noop() {},

  async confirmDeliver() {
    const key = this.data.pendingKey;
    if (!this.data.pickerVisible || !this.currentAction(key)) return false;
    const role = MESSENGER_ROLES[this.data.roleIndex];
    const channel = CHANNELS[this.data.channelIndex];
    if (!role || !role.id || !channel || !channel.id) {
      wx.showToast({ title: '请选转告人和渠道', icon: 'none' });
      return false;
    }
    return this.postStage(key, 'delivered', {
      messenger_role: role.id,
      channel: channel.id,
    });
  },

  onAck(e) {
    return this.postStage(e.currentTarget.dataset.key, 'help_acknowledged');
  },

  onVerify(e) {
    return this.postStage(e.currentTarget.dataset.key, 'caregiver_verified');
  },

  onClose(e) {
    return this.postStage(e.currentTarget.dataset.key, 'closed');
  },

  async postStage(key, stage, extra) {
    const entry = this.currentAction(key);
    if (!entry) return false;
    const allowed = {
      delivered: entry.current,
      help_acknowledged: entry.group === 'openHelp',
      caregiver_verified: entry.group === 'toVerify' || entry.mayVerify,
      closed: entry.group === 'closable',
    };
    if (allowed[stage] !== true) return false;
    const version = this.version;
    const token = this.getToken();
    this.setData({ busy: true });
    try {
      const result = await api({
        method: 'POST',
        path: `/mp/api/v1/pairs/${entry.pairId}/events`,
        token,
        data: { stage, business_day: entry.date, ...(stage === 'delivered' ? extra : { help_ref: entry.ref }) },
      });
      if (version !== this.version) return false;
      if (!this.sameBinding()) return this.invalidate();
      if (!result || result.business_day !== entry.date || !result.state || result.state[stage] !== true) {
        throw new Error('state_changed');
      }
      if (result.summary_updated === false) wx.showToast({ title: '已记录，汇总待刷新', icon: 'none' });
      else wx.showToast({ title: '已记录', icon: 'success' });
      await this.loadPending();
      return true;
    } catch (e) {
      if (version !== this.version) return false;
      if (!this.sameBinding() || isUnauthorizedError(e)) return this.invalidate();
      wx.showToast({ title: actionErrorMessage(e), icon: 'none' });
      await this.loadPending();
      return false;
    }
  },
});

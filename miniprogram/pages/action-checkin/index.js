const {
  authApi,
  finishHealthMutation,
  getSnapshot,
  guardHealthSensitivePage,
  requireToken,
  resumeHealthMutation,
  suspendHealthMutation,
  trackHealthMutation,
} = require('../elders/care-session');
const { normalizeList, normalizeSnapshot } = require('../elders/care-logic');
const { duchangDateKey } = require('../../utils/format');

const ACTION_PLANS = {
  heat: [
    { id: 'drink_water', title: '少量多次喝水', detail: '现在先喝一杯温水' },
    { id: 'avoid_noon', title: '避开中午外出', detail: '尽量在早晚办事' },
    { id: 'cool_rest', title: '到凉快处休息', detail: '开风扇或空调，留意身体反应' },
  ],
  cold: [
    { id: 'keep_warm', title: '及时添衣保暖', detail: '重点护好头、颈和手脚' },
    { id: 'avoid_fall', title: '减少湿滑路面外出', detail: '穿防滑鞋，走路慢一些' },
    { id: 'safe_heating', title: '安全使用取暖设备', detail: '保持通风，防止烫伤' },
  ],
  normal: [
    { id: 'check_weather', title: '出门前看天气', detail: '按都昌县天气准备衣物' },
    { id: 'carry_water', title: '随身带水', detail: '保持平常的喝水节奏' },
    { id: 'contact_family', title: '和家人报个平安', detail: '让家人知道今天的状态' },
  ],
};

// 首项仅代表未选择，既不默认填写完成情况，也不默认允许家属查看。
const CHOICES = {
  helpNote: ['不加说明', '请给我回电话', '请来看看我', '请帮我联系家人'],
  question1: ['不选', '完成', '部分完成', '未完成'],
  question2: ['不选', '家人', '邻里', '社区服务', '无'],
  question3: ['不选', '需要', '不需要', '不确定'],
  difficulty: ['不选', '天气不便', '往返不便', '用品不足', '时间冲突', '没有人手', '看不懂提示', '暂无困难'],
};
const DEBRIEF_FIELDS = ['question1', 'question2', 'question3', 'difficulty'];

function emptyDebrief() {
  return {
    question1: '', question2: '', question3: '', difficulty: '',
    question1Index: 0, question2Index: 0, question3Index: 0, difficultyIndex: 0,
    debriefOptin: false,
    debriefReceipt: '',
  };
}

// 只显示已经过家人编号和记录编号核对的回执，不把表单初值当成授权状态。
function savedDebrief(receipt) {
  return {
    ...emptyDebrief(),
    debriefReceipt: receipt.pair_id === null
      ? '本次已保存，未允许家属在照护详情查看这份回答。'
      : '本次已保存，已允许家属在照护详情查看这份回答。',
  };
}

function validChoice(name, value) {
  return value === '' || CHOICES[name].indexOf(value) > 0;
}

// 请求成功还要核对本次提交的家人和结果。页面切回前台时沿用同一份核对结果。
async function saveAction(kind, pairId, data) {
  // 三种写入分开列出，未知操作不得发送请求。
  let request;
  if (kind === 'confirm') {
    request = { method: 'POST', path: `/mp/api/v1/actions/${pairId}/confirm`, data };
  } else if (kind === 'help') {
    request = { method: 'POST', path: `/mp/api/v1/actions/${pairId}/help`, data };
  } else if (kind === 'debrief') {
    request = { method: 'POST', path: `/mp/api/v1/actions/${pairId}/debrief`, data };
  } else {
    throw new Error('unknown_action');
  }
  const result = await authApi(request);
  const expectedPair = kind === 'debrief' && !data.debrief_optin ? null : pairId;
  if (!result || result.pair_id !== expectedPair ||
      (kind === 'confirm' && !(typeof result.confirmed_at === 'string' && Number.isFinite(Date.parse(result.confirmed_at)))) ||
      (kind === 'help' && result.help_flag !== true) ||
      (kind === 'debrief' && !(Number.isSafeInteger(result.debrief_id) && result.debrief_id > 0))) {
    throw new Error('unconfirmed_action');
  }
  return result;
}
const CONTEXT_LOAD_ERROR = '未能核对这位家人的信息，请检查网络后重试。';
const UNSUPPORTED_PAIR_ERROR = '该家人的地点不在小程序当前都昌县服务范围，请在网页版管理。';

function actionPlan(trigger) {
  return (ACTION_PLANS[trigger] || ACTION_PLANS.normal)
    .map((item) => ({ ...item, checked: false }));
}

function weatherStatus(weather) {
  if (!weather || !weather.available) return '天气待更新';
  if (weather.stale) return '较早天气，待刷新';
  if (weather.trigger === 'heat') return '高温留意';
  if (weather.trigger === 'cold') return '低温留意';
  return '常规天气提示';
}

function restoreTodayActions(actions, today) {
  const status = today && typeof today === 'object' ? today : {};
  if (String(status.status_date || '') !== duchangDateKey()) {
    return {
      actions,
      selectedActions: [],
      confirmed: false,
      confirmedElsewhereCount: 0,
      helpRecorded: false,
    };
  }
  const stored = new Set(
    (Array.isArray(status.elder_actions) ? status.elder_actions : [])
      .slice(0, 20)
      .filter((item) => typeof item === 'string'),
  );
  // 只恢复当前清单仍认识的行动，旧版本 ID 不进入新的提交。
  const selectedActions = actions
    .map((item) => item.id)
    .filter((itemId) => stored.has(itemId));
  const selected = new Set(selectedActions);
  const actionsDoneCount = Math.max(
    0,
    Math.min(20, Math.floor(Number(status.actions_done_count) || 0)),
  );
  const confirmed = typeof status.confirmed_at === 'string'
    && Boolean(status.confirmed_at.trim())
    && actionsDoneCount >= 1;
  return {
    actions: actions.map((item) => ({ ...item, checked: selected.has(item.id) })),
    selectedActions,
    confirmed,
    // Web 或另一版清单的行动不伪装成本页已勾选项，同时保留当天已确认事实。
    confirmedElsewhereCount: confirmed
      ? Math.max(0, actionsDoneCount - selectedActions.length)
      : 0,
    helpRecorded: status.help_flag === true,
  };
}

function beginRequest(page, key) {
  const requestId = Number(page[key] || 0) + 1;
  page[key] = requestId;
  return { requestId, lifecycle: Number(page._lifecycleGeneration || 0) };
}

function requestIsActive(page, key, request) {
  return page._unloaded !== true
    && page._hidden !== true
    && Number(page._lifecycleGeneration || 0) === request.lifecycle
    && Number(page[key] || 0) === request.requestId;
}

function lifecycleIsActive(page, lifecycle) {
  return page._unloaded !== true && Number(page._lifecycleGeneration || 0) === lifecycle;
}

Page({
  data: {
    pairId: null,
    elderName: '家人',
    weather: normalizeSnapshot({}),
    weatherStatus: '天气待更新',
    actions: [],
    selectedActions: [],
    contextReady: false,
    loadError: '',
    confirmed: false,
    confirmedElsewhereCount: 0,
    helpRecorded: false,
    choices: CHOICES,
    helpNote: '', helpNoteIndex: 0,
    ...emptyDebrief(),
    busyAction: '',
    loading: true,
  },

  async onLoad(options) {
    this._unloaded = false;
    this._hidden = false;
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
    if (!requireToken()) return;
    const pairId = Number(options.pair_id || 0) || null;
    this._routePairId = pairId;
    this.setData({ pairId });
    if (!pairId) {
      this.setData({
        contextReady: false,
        actions: [],
        selectedActions: [],
        loadError: '缺少家人信息，请返回上一页重新选择。',
        loading: false,
      });
      wx.showToast({ title: '请选择一位家人', icon: 'none' });
      return;
    }
    await guardHealthSensitivePage(this, () => this.loadContext());
  },

  async onShow() {
    this._hidden = false;
    if (!requireToken()) return;
    const resumed = await resumeHealthMutation(this);
    if (this._unloaded || this._hidden) return;
    const resumedDebrief = resumed.resumed && resumed.kind === 'action-debrief';
    if (resumed.resumed) {
      const nextData = { busyAction: '', loading: true };
      if (resumedDebrief && resumed.ok && this.data.pairId && resumed.meta &&
          resumed.meta.pairId === this.data.pairId) {
        Object.assign(nextData, savedDebrief(resumed.value));
      }
      this.setData(nextData);
    }
    if (resumed.resumed && !requireToken()) return;
    if (!this.data.pairId && this._routePairId) this.setData({ pairId: this._routePairId, loading: true });
    await guardHealthSensitivePage(this, () => this.loadContext());
    if (this._unloaded || this._hidden || !resumedDebrief || !this.hasVerifiedContext() ||
        !resumed.meta || resumed.meta.pairId !== this.data.pairId) return;
    wx.showToast({
      title: resumed.ok ? this.data.debriefReceipt : '还不能确认是否保存，请核对后重试',
      icon: 'none',
    });
  },

  onHide() {
    suspendHealthMutation(this);
    this._hidden = true;
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
    this._contextRequestId = Number(this._contextRequestId || 0) + 1;
  },

  onUnload() {
    this._unloaded = true;
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
    this._contextRequestId = Number(this._contextRequestId || 0) + 1;
  },

  onSessionInvalidated() {
    this._healthConsentLoadedOnce = false;
    this._healthConsentLoadedToken = '';
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
    this._contextRequestId = Number(this._contextRequestId || 0) + 1;
    this._routePairId = null;
    if (this._unloaded) return;
    this.setData({
      pairId: null,
      elderName: '家人',
      weather: normalizeSnapshot({}),
      weatherStatus: '天气待更新',
      actions: [],
      selectedActions: [],
      contextReady: false,
      loadError: '',
      confirmed: false,
      confirmedElsewhereCount: 0,
      helpRecorded: false,
      helpNote: '', helpNoteIndex: 0,
      ...emptyDebrief(),
      busyAction: '',
      loading: false,
    });
  },

  onHealthConsentRequired() {
    this._healthConsentReloadPending = true;
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
    this._contextRequestId = Number(this._contextRequestId || 0) + 1;
    if (this._unloaded) return;
    this.setData({
      pairId: null,
      elderName: '家人',
      weather: normalizeSnapshot({}),
      weatherStatus: '天气待更新',
      actions: [],
      selectedActions: [],
      contextReady: false,
      loadError: '',
      confirmed: false,
      confirmedElsewhereCount: 0,
      helpRecorded: false,
      helpNote: '', helpNoteIndex: 0,
      ...emptyDebrief(),
      busyAction: '',
      loading: true,
    });
  },

  async loadContext() {
    if (this._unloaded || this._hidden) return;
    const request = beginRequest(this, '_contextRequestId');
    const pairId = Number(this.data.pairId || 0);
    if (!pairId) {
      this.setData({
        loading: false,
        contextReady: false,
        actions: [],
        selectedActions: [],
        loadError: '缺少家人信息，请返回上一页重新选择。',
      });
      return;
    }

    // 身份重新核验完成前先关闭所有个性化写入口，避免沿用旧人的行动上下文。
    this.setData({
      loading: true,
      contextReady: false,
      loadError: '',
      elderName: '家人',
      weather: normalizeSnapshot({}),
      weatherStatus: '天气待更新',
      actions: [],
      selectedActions: [],
      confirmed: false,
      confirmedElsewhereCount: 0,
      helpRecorded: false,
    });
    try {
      const [elderData, snapshot] = await Promise.all([
        authApi({ method: 'GET', path: `/mp/api/v1/elders?pair_id=${pairId}` }),
        getSnapshot().catch(() => ({})),
      ]);
      const elder = normalizeList(elderData, ['items', 'elders'])
        .find((item) => Number(item.pair_id) === pairId);
      if (!requestIsActive(this, '_contextRequestId', request)) return;
      if (!elder) throw new Error('not_found');
      if (elder.miniprogram_supported === false) {
        throw new Error('miniprogram_pair_unsupported');
      }
      const weather = normalizeSnapshot(snapshot);
      const plan = actionPlan(weather.stale ? '' : weather.trigger);
      const restored = restoreTodayActions(plan, elder.today);
      this.setData({
        elderName: elder.member && elder.member.name ? elder.member.name : '家人',
        weather,
        weatherStatus: weatherStatus(weather),
        // 较早天气只作可见参考，行动清单退回通用安全项，避免沿用过期风险判断。
        actions: restored.actions,
        selectedActions: restored.selectedActions,
        contextReady: true,
        loadError: '',
        confirmed: restored.confirmed,
        confirmedElsewhereCount: restored.confirmedElsewhereCount,
        helpRecorded: restored.helpRecorded,
      });
    } catch (error) {
      if (!requestIsActive(this, '_contextRequestId', request)) return;
      this.setData({
        elderName: '家人',
        weather: normalizeSnapshot({}),
        weatherStatus: '天气待更新',
        actions: [],
        selectedActions: [],
        contextReady: false,
        loadError: error && error.message === 'miniprogram_pair_unsupported'
          ? UNSUPPORTED_PAIR_ERROR
          : CONTEXT_LOAD_ERROR,
        confirmed: false,
        confirmedElsewhereCount: 0,
        helpRecorded: false,
      });
    } finally {
      if (requestIsActive(this, '_contextRequestId', request)) this.setData({ loading: false });
    }
  },

  hasVerifiedContext() {
    return !this._unloaded && !this._hidden && this.data.contextReady === true && Number(this.data.pairId || 0) > 0;
  },

  ensureContextReady() {
    if (this.hasVerifiedContext()) return true;
    if (!this._unloaded) wx.showToast({ title: '请先重新加载家人信息', icon: 'none' });
    return false;
  },

  onActionsChange(event) {
    if (!this.hasVerifiedContext() || this.data.busyAction) return;
    const allowed = new Set(this.data.actions.map((item) => item.id));
    const selectedActions = Array.isArray(event.detail.value)
      ? event.detail.value.filter((value) => allowed.has(value))
      : [];
    const selected = new Set(selectedActions);
    this.setData({
      selectedActions,
      confirmed: false,
      confirmedElsewhereCount: 0,
      actions: this.data.actions.map((item) => ({ ...item, checked: selected.has(item.id) })),
    });
  },

  onChoice(event) {
    if (!this.hasVerifiedContext() || this.data.busyAction) return;
    const field = event.currentTarget.dataset.field;
    if (!Object.prototype.hasOwnProperty.call(CHOICES, field)) return;
    const raw = event.detail.value;
    if (typeof raw !== 'number' && !(typeof raw === 'string' && /^\d+$/.test(raw))) return;
    const index = Number(raw);
    if (!Number.isInteger(index) || index < 0 || index >= CHOICES[field].length) return;
    this.setData({ [field]: index ? CHOICES[field][index] : '', [field + 'Index']: index });
  },

  onDebriefOptin(event) {
    if (!this.hasVerifiedContext() || this.data.busyAction) return;
    this.setData({ debriefOptin: event.detail.value === true });
  },

  async confirmActions() {
    if (!this.ensureContextReady()) return;
    if (this.data.busyAction) return;
    const allowed = new Set(this.data.actions.map((item) => item.id));
    const selectedActions = this.data.selectedActions.filter((value) => allowed.has(value));
    if (!selectedActions.length) {
      wx.showToast({ title: '请至少勾选一项', icon: 'none' });
      return;
    }
    const lifecycle = Number(this._lifecycleGeneration || 0);
    const pairId = Number(this.data.pairId);
    this.setData({ busyAction: 'confirm' });
    let mutation = null;
    try {
      mutation = trackHealthMutation(
        this,
        saveAction('confirm', pairId, { actions_done: selectedActions }),
        'action-confirm',
        { selectedActions: selectedActions.slice() }
      );
      await mutation;
      if (!lifecycleIsActive(this, lifecycle)) return;
      const selected = new Set(selectedActions);
      this.setData({
        selectedActions: selectedActions.slice(),
        actions: this.data.actions.map((item) => ({ ...item, checked: selected.has(item.id) })),
        confirmed: true,
        confirmedElsewhereCount: 0,
      });
      wx.showToast({ title: '今日行动已记录', icon: 'success' });
    } catch (error) {
      if (lifecycleIsActive(this, lifecycle)) wx.showToast({ title: '还不能确认是否记下，请刷新查看', icon: 'none' });
    } finally {
      finishHealthMutation(this, mutation);
      if (lifecycleIsActive(this, lifecycle)) this.setData({ busyAction: '' });
    }
  },

  requestHelp() {
    if (!this.ensureContextReady()) return;
    if (this.data.busyAction) return;
    const lifecycle = Number(this._lifecycleGeneration || 0);
    const updating = this.data.helpRecorded === true;
    const note = this.data.helpNote;
    if (!validChoice('helpNote', note) || (updating && !note)) {
      wx.showToast({ title: '请重新选择求助说明', icon: 'none' });
      return;
    }
    const pairId = Number(this.data.pairId);
    wx.showModal({
      title: updating ? '更新求助说明？' : '记下这次求助？',
      content: `${note ? note + '。' : ''}这里只保存求助记录，不会自动通知家人。请直接联系家人，紧急时拨打 120。`,
      confirmText: updating ? '更新说明' : '保存记录',
      confirmColor: '#b42318',
      success: async (result) => {
        if (!lifecycleIsActive(this, lifecycle)) return;
        if (!result.confirm) return;
        // 弹窗停留期间上下文可能失效，真正写入前必须再次核验。
        if (!this.ensureContextReady() || this.data.busyAction || Number(this.data.pairId) !== pairId) return;
        this.setData({ busyAction: 'help' });
        let mutation = null;
        try {
          mutation = trackHealthMutation(
            this,
            saveAction('help', pairId, { note }),
            'action-help'
          );
          await mutation;
          if (!lifecycleIsActive(this, lifecycle)) return;
          this.setData({ helpRecorded: true, helpNote: '', helpNoteIndex: 0 });
          wx.showToast({ title: updating ? '求助说明已更新' : '求助已记下', icon: 'success' });
        } catch (error) {
          if (lifecycleIsActive(this, lifecycle)) wx.showToast({ title: '还不能确认求助是否记下，请直接联系家人', icon: 'none' });
        } finally {
          finishHealthMutation(this, mutation);
          if (lifecycleIsActive(this, lifecycle)) this.setData({ busyAction: '' });
        }
      },
    });
  },

  callEmergency() {
    const lifecycle = Number(this._lifecycleGeneration || 0);
    wx.showModal({
      title: '拨打 120',
      content: '如有胸痛、呼吸困难、意识异常等紧急情况，请立即求助。确认后将打开电话拨号。',
      confirmText: '拨打 120',
      confirmColor: '#b42318',
      success: (result) => {
        if (lifecycleIsActive(this, lifecycle) && result.confirm) wx.makePhoneCall({ phoneNumber: '120' });
      },
    });
  },

  async submitDebrief() {
    if (!this.ensureContextReady()) return;
    if (this.data.busyAction) return;
    if (!DEBRIEF_FIELDS.every((key) => validChoice(key, this.data[key])) ||
        typeof this.data.debriefOptin !== 'boolean') {
      wx.showToast({ title: '选项有误，请重新选择', icon: 'none' });
      return;
    }
    if (!DEBRIEF_FIELDS.some((key) => this.data[key])) {
      wx.showToast({ title: '请至少选一项', icon: 'none' });
      return;
    }
    const lifecycle = Number(this._lifecycleGeneration || 0);
    const pairId = Number(this.data.pairId);
    this.setData({ busyAction: 'debrief', debriefReceipt: '' });
    let mutation = null;
    try {
      mutation = trackHealthMutation(
        this,
        saveAction('debrief', pairId, {
          question_1: this.data.question1,
          question_2: this.data.question2,
          question_3: this.data.question3,
          difficulty: this.data.difficulty,
          debrief_optin: this.data.debriefOptin,
        }),
        'action-debrief',
        { pairId }
      );
      const receipt = await mutation;
      if (!lifecycleIsActive(this, lifecycle) || pairId !== this.data.pairId) return;
      const saved = savedDebrief(receipt);
      this.setData(saved);
      wx.showToast({ title: saved.debriefReceipt, icon: 'none' });
    } catch (error) {
      if (lifecycleIsActive(this, lifecycle)) wx.showToast({ title: '还不能确认是否保存，请核对后重试', icon: 'none' });
    } finally {
      finishHealthMutation(this, mutation);
      if (lifecycleIsActive(this, lifecycle)) this.setData({ busyAction: '' });
    }
  },
});

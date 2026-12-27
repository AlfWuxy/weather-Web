const { boundPage } = require('../../utils/binding');

const emptyForm = { name: '', relation: '', age: '', gender: '', locationQuery: '', chronicText: '' };

function splitChronic(text) {
  const values = (text || '').split(/[,，]/).map((value) => value.trim()).filter(Boolean);
  return Array.from(new Set(values));
}

function formInput(field) {
  return function (event) {
    if (!this.data.ready || this.data.busy || !this.currentRequest()) return;
    const value = event.detail.value || '';
    this._dirty = true;
    this.setData({ [field]: field === 'chronicText' ? value : value.trim() });
  };
}

Page(boundPage({
  data: {
    mode: 'edit', pairId: null, loading: false, loadError: false, busy: false, ready: false,
    saveUnconfirmed: false, ...emptyForm,
  },

  onLoad(options) {
    const mode = options.mode === 'create' ? 'create' : 'edit';
    const pairId = options.pair_id ? parseInt(options.pair_id, 10) : null;
    this.setData({ mode, pairId });
  },

  refresh() {
    const sameDraft = this._draft && this._draft.sameBinding();
    if (sameDraft && this._createResult) {
      // 重新打开后由当前页面接收创建结果，未确认的草稿保留，避免自动重复提交。
      const result = this._createResult;
      const request = this.beginRequest({ ready: false, loading: true, busy: false, loadError: false });
      this._draft = request;
      if (!request) return;
      return request.afterWrites(() => result.then((saved) => {
        if (!request.current()) return;
        this._createResult = null;
        this._dirty = !saved;
        this.setData({ ...(saved ? emptyForm : {}), ready: true, loading: false, saveUnconfirmed: !saved });
      }));
    }
    if (sameDraft && this._dirty && !this.data.busy) {
      this._draft = this.beginRequest({ ready: false });
      if (this._draft) return this._draft.afterWrites(() => this.setData({ ready: true }));
      return;
    }
    this._createResult = null;
    this._dirty = false;
    if (this.data.mode === 'create') {
      this._draft = this.beginRequest({ ...emptyForm, ready: false, loading: false, busy: false, loadError: false, saveUnconfirmed: false });
      if (this._draft) return this._draft.afterWrites(() => this.setData({ ready: true }));
      return;
    }
    if (this.data.pairId) return this.loadPair(this.data.pairId);
    this.setData({ ready: false, loadError: true });
  },

  loadPair(pairId) {
    const request = this.beginRequest({ ...emptyForm, ready: false, busy: false });
    if (!request) return;
    return request.run({ method: 'GET', path: `/mp/api/v1/elders?pair_id=${pairId}` }, (elders) => {
      if (!Array.isArray(elders)) throw new Error('invalid_elders');
      const item = elders.find((row) => row.pair_id === pairId);
      if (!item) {
        this.setData({ loadError: true });
        wx.showToast({ title: '未找到该老人', icon: 'none' });
        return;
      }
      const member = item.member || {};
      if (item.member !== null && (!item.member || !Array.isArray(member.chronic_diseases))) {
        throw new Error('invalid_member');
      }
      this._draft = request;
      this.setData({
        locationQuery: item.location_query || item.community_code || '',
        chronicText: (member.chronic_diseases || []).join(', '),
        name: member.name || '', relation: member.relation || '',
        age: member.age == null ? '' : String(member.age), gender: member.gender || '', ready: true,
      });
    });
  },

  onName: formInput('name'),
  onRelation: formInput('relation'),
  onAge: formInput('age'),
  onGender: formInput('gender'),
  onLocation: formInput('locationQuery'),
  onChronic: formInput('chronicText'),

  onSave() {
    const request = this.currentRequest();
    if (!request || !this.data.ready || this.data.busy) return;
    const { mode, pairId, name, relation, age, gender, locationQuery, chronicText } = this.data;
    if (!locationQuery || (mode === 'create' && !name)) {
      wx.showToast({ title: !locationQuery ? '请先填好天气按哪里看' : '请填写称呼', icon: 'none' });
      return;
    }
    const creating = mode === 'create';
    const data = { location_query: locationQuery, chronic_diseases: splitChronic(chronicText) };
    if (creating) Object.assign(data, { name, relation, age: age ? parseInt(age, 10) : null, gender });
    const saving = request.run({
      method: creating ? 'POST' : 'PATCH', path: creating ? '/mp/api/v1/elders' : `/mp/api/v1/elders/${pairId}`, data,
    }, () => {
      wx.showToast({ title: creating ? '已添加' : '已保存', icon: 'success' });
      this.back();
    });
    if (creating) this._createResult = request.pendingWrite();
    return saving;
  },

  onCancel() {
    this.back();
  },
}));

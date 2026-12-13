const { api, isUnauthorizedError } = require('../../utils/request');

// 与公开乡镇目录逐项比对。保存的后缀表示本人明确选择县级参考，不表示乡镇实况。
const TOWNS = [
  '都昌镇', '周溪镇', '三汊港镇', '中馆镇', '大沙镇', '万户镇', '南峰镇', '土塘镇',
  '大港镇', '蔡岭镇', '徐埠镇', '左里镇', '和合乡', '阳峰乡', '芗溪乡', '狮山乡',
  '鸣山乡', '春桥乡', '苏山乡', '多宝乡', '汪墩乡', '西源乡', '北山乡', '大树乡',
];
const NO_REFERENCE = '暂不使用都昌县参考';
const REFERENCES = [NO_REFERENCE, '都昌县（县级参考）', ...TOWNS.map(town => '都昌县' + town + '（县级参考）')];

function currentChoice(item) {
  // 不把历史档案中的自由填写内容带入界面，也不据此替家庭选择地区。
  const query = typeof item.location_query === 'string' ? item.location_query.trim() : '';
  const region = typeof item.community_code === 'string' ? item.community_code.trim() : '';
  return query === region && REFERENCES.includes(query) ? '保留' + query : '保留原记录';
}

function parsePairId(value) {
  const text = String(value || '').trim();
  if (!/^[1-9]\d*$/.test(text)) return null;
  const pairId = Number(text);
  return Number.isSafeInteger(pairId) ? pairId : null;
}

function showInvalidPairAndReturn() {
  wx.showModal({
    title: '无法打开',
    content: '监测对象不存在或链接已失效，将返回监测对象列表。',
    showCancel: false,
    complete: () => wx.reLaunch({ url: '/pages/elders/index' }),
  });
}

function splitChronic(text) {
  const raw = (text || '').split(/[,，]/).map((s) => s.trim()).filter(Boolean);
  // 慢病类别去重，保留用户原始顺序。
  const seen = new Set();
  const out = [];
  raw.forEach((x) => {
    if (seen.has(x)) return;
    seen.add(x);
    out.push(x);
  });
  return out;
}

function parseOptionalAge(value) {
  const text = String(value || '').trim();
  if (!text) return { valid: true, value: null };
  if (!/^\d{1,3}$/.test(text)) return { valid: false, value: null };
  const age = Number(text);
  return { valid: age >= 1 && age <= 150, value: age };
}

function normalizeOptionalGender(value) {
  const text = String(value || '').trim();
  if (!text) return { valid: true, value: '' };
  const aliases = {
    男: '男性',
    男性: '男性',
    女: '女性',
    女性: '女性',
    其他: '其他',
    未知: '未知',
  };
  return { valid: !!aliases[text], value: aliases[text] || '' };
}

Page({
  data: {
    mode: 'edit',
    pairId: null,
    name: '',
    relation: '',
    age: '',
    gender: '',
    referenceOptions: [],
    referenceIndex: 0,
    ready: false,
    chronicText: '',
    busy: false,
  },

  getToken() {
    return (wx.getStorageSync('api_token') || '').trim();
  },

  async onLoad(options = {}) {
    const mode = options.mode === 'create' ? 'create' : 'edit';
    const pairId = parsePairId(options.pair_id);
    const referenceOptions = [mode === 'create' ? '请选择参考范围' : '保留原记录', ...REFERENCES];
    this.setData({ mode, pairId, referenceOptions });

    if (mode === 'edit' && !pairId) {
      showInvalidPairAndReturn();
      return;
    }
    const token = this.getToken();
    if (!token) {
      wx.reLaunch({ url: '/pages/bind-token/index' });
      return;
    }
    this.sameBinding = () => token === this.getToken();
    if (mode === 'create') {
      this.setData({ ready: true });
      return;
    }
    try {
      const elders = await api({ method: 'GET', path: '/mp/api/v1/elders?pair_id=' + pairId, token });
      if (!this.validBinding()) return;
      const item = Array.isArray(elders) && elders.length === 1 && elders[0];
      if (!item || item.pair_id !== pairId) {
        showInvalidPairAndReturn();
        return;
      }
      const chronic = (item.member && item.member.chronic_diseases) ? item.member.chronic_diseases : [];
      this.setData({
        referenceOptions: [currentChoice(item), ...REFERENCES],
        chronicText: (chronic || []).join(', '),
        ready: true,
      });
    } catch (e) {
      if (isUnauthorizedError(e) || !this.validBinding()) return;
      wx.showToast({ title: '加载失败', icon: 'none' });
    }
  },

  onShow() {
    if (this.sameBinding) this.validBinding();
  },

  onUnload() {
    this.sameBinding = null;
  },

  validBinding() {
    if (!this.sameBinding) return false;
    if (this.sameBinding()) return true;
    this.sameBinding = null;
    this.setData({ ready: false, name: '', relation: '', age: '', gender: '', chronicText: '',
      referenceOptions: [], referenceIndex: 0, pairId: null });
    wx.reLaunch({ url: this.getToken() ? '/pages/elders/index' : '/pages/bind-token/index' });
    return false;
  },

  onName(e) { this.setData({ name: (e.detail.value || '').trim() }); },
  onRelation(e) { this.setData({ relation: (e.detail.value || '').trim() }); },
  onAge(e) { this.setData({ age: (e.detail.value || '').trim() }); },
  onGender(e) { this.setData({ gender: (e.detail.value || '').trim() }); },
  onReference(e) {
    const raw = e && e.detail && e.detail.value;
    const index = typeof raw === 'number' || (typeof raw === 'string' && /^(?:0|[1-9]\d*)$/.test(raw))
      ? Number(raw) : NaN;
    if (!Number.isInteger(index) || index < 0 || index > REFERENCES.length) {
      this.setData({ referenceIndex: 0 });
      return;
    }
    this.setData({ referenceIndex: index });
  },
  onChronic(e) { this.setData({ chronicText: e.detail.value || '' }); },

  async onSave() {
    if (this.data.busy || !this.data.ready || !this.validBinding()) return;
    const token = this.getToken();
    const index = this.data.referenceIndex;
    const selected = Number.isInteger(index) && index > 0 && index <= REFERENCES.length
      ? REFERENCES[index - 1] : null;
    if (!selected && (this.data.mode === 'create' || index !== 0)) {
      wx.showToast({ title: '请先选择参考范围', icon: 'none' });
      return;
    }
    const chronic = splitChronic(this.data.chronicText);
    if (chronic.length > 20 || chronic.some((item) => item.length > 50)) {
      wx.showToast({ title: '慢病类别填写过多或过长', icon: 'none' });
      return;
    }
    const age = parseOptionalAge(this.data.age);
    if (this.data.mode === 'create' && !age.valid) {
      wx.showToast({ title: '年龄需为 1-150 的整数', icon: 'none' });
      return;
    }
    const gender = normalizeOptionalGender(this.data.gender);
    if (this.data.mode === 'create' && !gender.valid) {
      wx.showToast({ title: '性别请填写男性、女性、其他或未知', icon: 'none' });
      return;
    }
    this.setData({ busy: true });
    try {
      if (this.data.mode === 'create') {
        if (!this.data.name) {
          wx.showToast({ title: '请填写称呼/姓名', icon: 'none' });
          return;
        }
        await api({
          method: 'POST',
          path: '/mp/api/v1/elders',
          token,
          data: {
            name: this.data.name,
            relation: this.data.relation,
            age: age.value,
            gender: gender.value,
            location_query: selected,
            chronic_diseases: chronic,
          },
        });
        if (!this.validBinding()) return;
        wx.showToast({ title: '已创建', icon: 'success' });
        wx.navigateBack();
      } else {
        await api({
          method: 'PATCH',
          path: `/mp/api/v1/elders/${this.data.pairId}`,
          token,
          data: {
            // 保留旧值时不回传原地点，也不覆盖原来的社区标识。
            ...(selected ? { location_query: selected } : {}),
            chronic_diseases: chronic,
          },
        });
        if (!this.validBinding()) return;
        wx.showToast({ title: '已保存', icon: 'success' });
        wx.navigateBack();
      }
    } catch (e) {
      if (isUnauthorizedError(e) || !this.validBinding()) return;
      if (e && e.code === 'not_found') {
        showInvalidPairAndReturn();
        return;
      }
      wx.showToast({ title: '保存失败', icon: 'none' });
    } finally {
      this.setData({ busy: false });
    }
  },

  onCancel() {
    wx.navigateBack();
  },
});

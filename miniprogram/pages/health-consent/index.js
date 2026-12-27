const {
  authApi,
  extractRequiredHealthConsentVersion,
  finishHealthMutation,
  invalidateHealthConsent,
  markHealthConsentCurrent,
  releaseHealthConsentNavigation,
  requireToken,
  resumeHealthMutation,
  suspendHealthMutation,
  trackHealthMutation,
} = require('../elders/care-session');

function lifecycleIsActive(page, lifecycle) {
  return page._unloaded !== true
    && page._hidden !== true
    && Number(page._lifecycleGeneration || 0) === lifecycle;
}

// 版本过期也会返回未授权。只有回执时间确实已清空，才能确认撤回。
function withdrawalConfirmed(receipt) {
  return receipt && receipt.health_consent_current === false
    && receipt.health_consented_at === null
    && Boolean(extractRequiredHealthConsentVersion(receipt, ''));
}

function formatConsentTimeUtc(value) {
  const timestamp = Date.parse(String(value || '').trim());
  if (!Number.isFinite(timestamp)) return '';
  return new Date(timestamp).toISOString().replace('.000Z', 'Z');
}

Page({
  data: {
    agreed: false,
    manageMode: false,
    consentCurrent: false,
    requiredVersion: '',
    consentTimeUtc: '',
    loading: true,
    busy: false,
    loadError: '',
    statusHint: '',
  },

  async onLoad(options) {
    this._unloaded = false;
    this._hidden = false;
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
    this._fallbackVersion = extractRequiredHealthConsentVersion({
      required_health_consent_version: options && options.required_version,
    }, '');
    this.setData({ manageMode: Boolean(options && String(options.manage) === '1') });
    if (!requireToken()) return;
    await this.loadConsentStatus();
  },

  async onShow() {
    this._hidden = false;
    if (!requireToken()) return;
    const shouldRecover = this._resumeStatusPending === true || Boolean(this._healthMutationResumePromise);
    if (!shouldRecover) return;
    await resumeHealthMutation(this);
    if (this._unloaded || this._hidden) return;
    if (!requireToken()) return;
    this._resumeStatusPending = false;
    this.setData({ busy: false, loading: true });
    await this.loadConsentStatus();
  },

  onHide() {
    if (this.data.loading || this.data.busy) {
      this._resumeStatusPending = true;
      this._resumeConsentOperation = this._activeConsentOperation || 'load';
    }
    suspendHealthMutation(this);
    this._withdrawModalOpen = false;
    this._hidden = true;
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
  },

  onUnload() {
    this._unloaded = true;
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
    releaseHealthConsentNavigation();
  },

  onSessionInvalidated() {
    this._lifecycleGeneration = Number(this._lifecycleGeneration || 0) + 1;
    if (this._unloaded) return;
    this._resumeStatusPending = false;
    this._resumeConsentOperation = '';
    this._activeConsentOperation = '';
    this.setData({
      agreed: false,
      consentCurrent: false,
      requiredVersion: '',
      consentTimeUtc: '',
      loading: false,
      busy: false,
      loadError: '',
      statusHint: '',
    });
  },

  loadConsentStatus() {
    const lifecycle = Number(this._lifecycleGeneration || 0);
    if (this._statusLoadPromise && this._statusLoadLifecycle === lifecycle) {
      return this._statusLoadPromise;
    }
    const pending = this._loadConsentStatus(lifecycle);
    this._statusLoadPromise = pending;
    this._statusLoadLifecycle = lifecycle;
    pending.then(
      () => {
        if (this._statusLoadPromise === pending) this._statusLoadPromise = null;
      },
      () => {
        if (this._statusLoadPromise === pending) this._statusLoadPromise = null;
      }
    );
    return pending;
  },

  async _loadConsentStatus(lifecycle) {
    this.setData({ loading: true, loadError: '', statusHint: '' });
    try {
      const data = await authApi({ method: 'GET', path: '/mp/api/v1/health-consent' });
      if (!lifecycleIsActive(this, lifecycle)) return;
      const requiredVersion = extractRequiredHealthConsentVersion(data, this._fallbackVersion);
      if (!requiredVersion || !data || typeof data.health_consent_current !== 'boolean') {
        throw new Error('health_consent_status_missing');
      }
      const recoveryOperation = this._resumeConsentOperation || '';
      if (data && data.health_consent_current === true) {
        markHealthConsentCurrent(requiredVersion);
        this._resumeConsentOperation = '';
        this.setData({
          requiredVersion,
          consentCurrent: true,
          consentTimeUtc: formatConsentTimeUtc(data.health_consented_at),
          loading: false,
          statusHint: recoveryOperation === 'withdraw'
            ? '服务器显示仍有单独同意。请核实后再决定是否撤回。'
            : '当前版本已经完成单独同意。',
        });
        if (!this.data.manageMode) this.returnToPrivatePage();
        return;
      }
      this._resumeConsentOperation = '';
      if (recoveryOperation === 'withdraw') {
        invalidateHealthConsent();
        if (!withdrawalConfirmed(data)) {
          this.setData({
            loading: false, consentCurrent: false, agreed: false, consentTimeUtc: '',
            loadError: '暂时无法确认是否已撤回并删除资料，请重新加载核对。授权过期也会关闭私密功能。',
          });
          return;
        }
        this.setData({ consentCurrent: false, consentTimeUtc: '', agreed: false, loading: false });
        wx.showToast({ title: '已撤回，相关健康资料已删除', icon: 'none' });
        wx.reLaunch({ url: '/pages/home/index' });
        return;
      }
      this.setData({
        agreed: recoveryOperation === 'submit' ? false : this.data.agreed,
        requiredVersion,
        consentCurrent: false,
        consentTimeUtc: '',
        loading: false,
        statusHint: recoveryOperation === 'submit'
          ? '本次单独同意尚未生效，请重新阅读并勾选。'
          : '',
      });
    } catch (error) {
      if (!lifecycleIsActive(this, lifecycle)) return;
      this.setData({
        loading: false,
        loadError: '授权说明暂时没有加载出来。请检查网络后重试，当前不会显示或提交私密健康资料。',
      });
    }
  },

  onAgreementChange(event) {
    const values = event && event.detail && Array.isArray(event.detail.value)
      ? event.detail.value
      : [];
    this.setData({
      agreed: values.includes('health-consent'),
      statusHint: '',
    });
  },

  async submitConsent() {
    if (this.data.busy || this.data.loading || this.data.loadError || this._unloaded || this._hidden) return;
    if (!this.data.agreed) {
      this.setData({ statusHint: '请先勾选单独同意，并确认你有权管理这位成年家人的资料。' });
      wx.showToast({ title: '请先勾选单独同意', icon: 'none' });
      return;
    }
    const version = extractRequiredHealthConsentVersion({
      required_health_consent_version: this.data.requiredVersion,
    }, '');
    if (!version) {
      this.setData({ statusHint: '缺少服务端要求的同意版本，请重新加载后再试。' });
      return;
    }
    const lifecycle = Number(this._lifecycleGeneration || 0);
    this.setData({ busy: true, statusHint: '' });
    this._activeConsentOperation = 'submit';
    let mutation = null;
    try {
      mutation = trackHealthMutation(this, authApi({
        method: 'POST',
        path: '/mp/api/v1/health-consent',
        data: {
          consent: true,
          health_consent_version: version,
        },
      }));
      const result = await mutation;
      if (!lifecycleIsActive(this, lifecycle)) return;
      if (!result || result.health_consent_current !== true
          || extractRequiredHealthConsentVersion(result, '') !== version
          || !formatConsentTimeUtc(result.health_consented_at)) {
        throw new Error('health_consent_unconfirmed');
      }
      markHealthConsentCurrent(version);
      wx.showToast({ title: '已完成单独同意', icon: 'success' });
      if (this.data.manageMode) {
        this.setData({
          agreed: false,
          consentCurrent: true,
          consentTimeUtc: formatConsentTimeUtc(result && result.health_consented_at),
          busy: false,
          statusHint: '当前版本已经完成单独同意。',
        });
      } else {
        this.returnToPrivatePage();
      }
    } catch (error) {
      if (!lifecycleIsActive(this, lifecycle)) return;
      const requiredVersion = extractRequiredHealthConsentVersion(error && error.data, version);
      this.setData({
        agreed: false,
        requiredVersion,
        statusHint: requiredVersion !== version
          ? '授权说明版本已更新，请重新阅读并勾选。'
          : '还不能确认授权是否生效，请重新打开本页核对。',
      });
    } finally {
      finishHealthMutation(this, mutation);
      if (this._activeConsentOperation === 'submit') this._activeConsentOperation = '';
      if (lifecycleIsActive(this, lifecycle)) this.setData({ busy: false });
    }
  },

  withdrawConsent() {
    if (this.data.busy || this.data.loading || this.data.loadError || !this.data.manageMode ||
        !this.data.consentCurrent || this._unloaded || this._hidden || this._withdrawModalOpen) return;
    const lifecycle = Number(this._lifecycleGeneration || 0);
    this._withdrawModalOpen = true;
    let decided = false;
    wx.showModal({
      title: '撤回并删除健康资料？',
      content: '你和家人的健康筛查、日记、用药、事后记录、通知及健康资料会被删除，慢病信息、行动选项和求助说明会被清空。删除后无法恢复。家人基本档案、确认和求助状态会保留。账号仍保持登录，可以看公开天气。要保留资料，请点“取消”。',
      showCancel: true,
      cancelText: '取消',
      confirmText: '确认撤回',
      confirmColor: '#b42318',
      success: async (result) => {
        if (decided || !lifecycleIsActive(this, lifecycle)) return;
        decided = true;
        this._withdrawModalOpen = false;
        if (!result || result.confirm !== true ||
            result.cancel === true || this.data.busy || !this.data.consentCurrent) return;
        this.setData({ busy: true, statusHint: '' });
        this._activeConsentOperation = 'withdraw';
        let mutation = null;
        try {
          mutation = trackHealthMutation(
            this,
            authApi({ method: 'DELETE', path: '/mp/api/v1/health-consent' })
          );
          const receipt = await mutation;
          if (!lifecycleIsActive(this, lifecycle)) return;
          if (!withdrawalConfirmed(receipt)) throw new Error('withdrawal_unconfirmed');
          invalidateHealthConsent();
          this.setData({ consentCurrent: false, consentTimeUtc: '', agreed: false });
          wx.showToast({ title: '已撤回，相关健康资料已删除', icon: 'none' });
          wx.reLaunch({ url: '/pages/home/index' });
        } catch (error) {
          if (lifecycleIsActive(this, lifecycle)) {
            invalidateHealthConsent();
            this._resumeConsentOperation = 'withdraw';
            this.setData({
              consentCurrent: false, consentTimeUtc: '', agreed: false,
              loadError: '暂时无法确认是否已撤回并删除资料。请检查网络后点“重新加载”核对，先不要重复提交。',
            });
          }
        } finally {
          finishHealthMutation(this, mutation);
          if (this._activeConsentOperation === 'withdraw') this._activeConsentOperation = '';
          if (lifecycleIsActive(this, lifecycle)) this.setData({ busy: false });
        }
      },
      fail: () => {
        decided = true;
        if (lifecycleIsActive(this, lifecycle)) this._withdrawModalOpen = false;
      },
    });
  },

  returnToPrivatePage() {
    if (this._unloaded) return;
    const pages = typeof getCurrentPages === 'function' ? getCurrentPages() : [];
    if (pages.length > 1) {
      wx.navigateBack({ fail: () => this.goPublicHome() });
      return;
    }
    this.goPublicHome();
  },

  goPublicHome() {
    if (this._unloaded) return;
    // 拒绝或无法核验时销毁私人页面栈，只保留公开天气入口。
    wx.reLaunch({ url: '/pages/home/index' });
  },

  retry() {
    if (!this.data.loading && !this.data.busy) this.loadConsentStatus();
  },

  openPrivacy() {
    if (!this._unloaded) wx.navigateTo({ url: '/pages/privacy/index' });
  },
});

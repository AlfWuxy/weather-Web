const {
  clear,
  getToken,
  tokenApi,
} = require('../elders/care-session');
const { clearAcquisitionContext } = require('../../utils/share');

Page({
  data: {
    busy: false,
    loggedIn: false,
  },

  onShow() {
    this.setData({ loggedIn: !!getToken(), busy: false });
  },

  onSessionInvalidated() {
    this.setData({ loggedIn: false, busy: false });
  },

  goAccount() {
    wx.navigateTo({ url: '/pages/account/index' });
  },

  goLogin() {
    wx.navigateTo({ url: '/pages/bind-token/index' });
  },

  goAccountLink() {
    wx.navigateTo({ url: '/pages/bind-token/index?mode=link' });
  },

  goPrivacy() {
    wx.navigateTo({ url: '/pages/privacy/index' });
  },

  goHealthConsent() {
    if (!getToken()) {
      this.goLogin();
      return;
    }
    wx.navigateTo({ url: '/pages/health-consent/index?manage=1' });
  },

  goAgreement() {
    wx.navigateTo({ url: '/pages/agreement/index' });
  },

  goAbout() {
    wx.navigateTo({ url: '/pages/about/index' });
  },

  goTransparency() {
    wx.navigateTo({ url: '/pages/transparency/index' });
  },

  logout() {
    if (this.data.busy) return;
    wx.showModal({
      title: '退出登录？',
      content: '退出后，这台设备仍能看天气。退出不会撤回健康授权，也不会删除账号里的家人资料。下次打开“照护”需要重新登录。',
      confirmText: '退出登录',
      success: async (result) => {
        if (!result.confirm) return;
        const sessionToken = getToken();
        let logoutRequest = null;
        try {
          if (sessionToken) {
            logoutRequest = tokenApi(sessionToken, {
              method: 'POST',
              path: '/mp/api/v1/auth/logout',
            });
          }
        } catch (error) {
          logoutRequest = null;
        }
        clear();
        clearAcquisitionContext();
        this.setData({ loggedIn: false, busy: false });
        wx.reLaunch({ url: '/pages/home/index' });
        try {
          if (logoutRequest) await logoutRequest;
          else if (sessionToken) throw new Error('logout_request_not_started');
        } catch (error) {
          // 远端注销失败时，本机私人数据仍已立即清除。
          wx.showModal({
            title: '本机已退出',
            content: '这台设备上的私人数据已清除。暂时无法确认服务器是否已结束这次登录，登录到期后会自动失效。',
            showCancel: false,
          });
        }
      },
    });
  },
});

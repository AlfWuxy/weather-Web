const { api } = require('./request');

const TOKEN_KEY = 'api_token';

function storedToken() {
  return wx.getStorageSync(TOKEN_KEY) || '';
}

function boundToken() {
  return storedToken().trim();
}

async function bindToken(token) {
  await api({ method: 'GET', path: '/mp/api/v1/me', token });
  wx.setStorageSync(TOKEN_KEY, token);
}

function clearCurrentToken(token) {
  // 请求发出后可能已重新绑定，旧响应只可清除原凭证。
  if (boundToken() !== token) return false;
  wx.removeStorageSync(TOKEN_KEY);
  return true;
}

async function revokeBinding() {
  const token = boundToken();
  if (token) {
    try {
      await api({ method: 'POST', path: '/mp/api/v1/token/revoke', token });
    } catch (error) {
      if (error.message !== 'unauthorized') throw error;
    }
  }
  return clearCurrentToken(token);
}

module.exports = { storedToken, boundToken, bindToken, clearCurrentToken, revokeBinding };

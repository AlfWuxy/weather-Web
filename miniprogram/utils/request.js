const { API_BASE_URL } = require('../config');

function request({ method, path, token, data }) {
  return new Promise((resolve, reject) => {
    if (!API_BASE_URL) {
      reject(new Error('miniapp_api_base_missing'));
      return;
    }
    wx.request({
      url: `${API_BASE_URL}${path}`,
      method: method || 'GET',
      data: data || undefined,
      header: Object.assign(
        { 'Content-Type': 'application/json' },
        token ? { Authorization: `Bearer ${token}` } : {}
      ),
      success: (res) => resolve(res),
      fail: (err) => reject(new Error((err && (err.errMsg || err.message)) || 'network_failed')),
    });
  });
}

async function api({ method, path, token, data, includeMeta = false }) {
  const res = await request({ method, path, token, data });
  const body = res.data || {};
  const successful = res.statusCode >= 200 && res.statusCode < 300;
  if (!successful || !body.success) {
    const message = res.statusCode === 401 ? 'unauthorized' : (body.error || body.message || 'request_failed');
    const error = new Error(message);
    error.statusCode = res.statusCode;
    throw error;
  }
  return includeMeta ? body : body.data;
}

module.exports = { api };

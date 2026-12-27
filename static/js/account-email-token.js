(() => {
  'use strict';

  const field = document.getElementById('email-token');
  const purpose = document.getElementById('email-purpose').value;
  window.addEventListener('pagehide', () => { field.value = ''; });

  // 邮件中的验证码只填到表单里。先去掉地址栏片段，提交由本人确认。
  const code = window.location.hash.slice(1);
  if (!code) return;
  try {
    window.history.replaceState(null, '', '?purpose=' + encodeURIComponent(purpose));
  } catch {
    // 浏览器不允许改写地址时，保留手动粘贴入口。
    return;
  }
  if (code.length !== 43 || !/^[A-Za-z0-9_-]+$/.test(code)) return;
  field.value = code;
  document.getElementById('email-token-help').textContent =
    '已从邮件链接填入验证码。请确认是你本人申请的，再点下方按钮。';
})();

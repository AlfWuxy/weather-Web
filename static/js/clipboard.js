/* Lightweight clipboard helper for HTTP + older browsers.
 *
 * navigator.clipboard requires a secure context (HTTPS / localhost) in most browsers.
 * Our pilot server may run on plain HTTP, so we provide a safe fallback.
 */
(function () {
  'use strict';

  function fallbackCopy(text) {
    const textarea = document.createElement('textarea');
    textarea.value = String(text ?? '');
    textarea.setAttribute('readonly', '');
    textarea.style.position = 'fixed';
    textarea.style.top = '-9999px';
    try {
      document.body.appendChild(textarea);
      textarea.focus();
      textarea.select();
      return Boolean(document.execCommand('copy'));
    } catch {
      return false;
    } finally {
      textarea.remove();
    }
  }

  async function copyText(text) {
    const value = String(text ?? '');
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      try {
        await navigator.clipboard.writeText(value);
        return true;
      } catch (e) {
        // 浏览器未授予剪贴板权限时尝试传统复制。
      }
    }
    return fallbackCopy(value);
  }

  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-copy-target]');
    if (!button || button.disabled) return;
    const source = document.getElementById(button.dataset.copyTarget);
    if (!source) return;

    const original = button.innerHTML;
    button.disabled = true;
    const copied = await copyText(source.value ?? source.textContent);
    if (!copied && source.select) source.select();
    button.classList.toggle('btn-success', copied);
    button.textContent = copied ? '已复制' : '请手动复制选中文字';
    window.setTimeout(() => {
      button.disabled = false;
      button.classList.remove('btn-success');
      button.innerHTML = original;
    }, 1200);
  });

  window.CWClipboard = window.CWClipboard || {};
  window.CWClipboard.copyText = copyText;
})();


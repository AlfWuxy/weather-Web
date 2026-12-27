// 复制到本机剪贴板，不替用户发送消息。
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

  async function copyText(text, stillCurrent) {
    const value = String(text ?? '');
    if (!value.trim()) return false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(value);
        return true;
      }
    } catch {
      // 等待用户授权也可能跨过天气截止时间。回退前再核对原文。
    }
    return (!stillCurrent || stillCurrent()) && fallbackCopy(value);
  }

  // 没有脚本时文本框只显示中性说明。核对时效后才展示带天气的正文。
  function watchReminder(source) {
    const data = source.dataset;
    const button = document.getElementById(data.reminderButton);
    const notice = document.getElementById(data.reminderNotice);
    const neutral = source.value;
    const start = Number(data.serverMs);
    const duration = Number(data.untilMs) - start;
    const clock = window.performance;
    let timer;
    let retired = false;
    const retire = () => {
      retired = true;
      source.value = neutral;
      source.defaultValue = neutral;
      delete data.weatherText;
      if (button) {
        button.textContent = data.neutralLabel;
        button.dataset.retired = 'true';
        button.dataset.alertKind = '';
      }
      if (notice) notice.textContent = '这份天气已过期，请刷新页面。复制时不会带上旧天气。';
    };
    if (!Number.isSafeInteger(start) || start <= 0 || !Number.isSafeInteger(duration)
        || duration <= 0 || duration > 86400000 || !data.weatherText || !clock?.now) {
      retire();
      return;
    }
    let tick = clock.now();
    let wall = Date.now();
    const navigation = clock.getEntriesByType?.('navigation')?.[0];
    let elapsed = Math.max(0, tick - (navigation?.requestStart || 0));
    function check() {
      if (retired) return;
      window.clearTimeout(timer);
      // 页面休眠和设备时钟回拨都不能让旧提醒重新生效。
      const nextTick = clock.now();
      const nextWall = Date.now();
      elapsed += Math.max(0, nextTick - tick, nextWall - wall);
      tick = nextTick;
      wall = nextWall;
      if (!Number.isFinite(elapsed) || elapsed >= duration) {
        retire();
        return;
      }
      timer = window.setTimeout(check, duration - elapsed);
    }
    check();
    if (retired) return;
    source.value = data.weatherText;
    if (button) button.textContent = '复制提醒的话';
    if (notice) notice.textContent = '这份天气有效到北京时间 ' + data.untilLabel + '，之后请刷新。';
    source.checkReminder = check;
    source.addEventListener('copy', event => {
      check();
      if (!retired) return;
      event.preventDefault();
      event.clipboardData?.setData('text/plain', neutral);
    });
    button?.addEventListener('click', check, true);
    window.addEventListener('pageshow', check);
    window.addEventListener('focus', check);
    document.addEventListener('visibilitychange', check);
  }

  for (const source of document.querySelectorAll?.('textarea[data-weather-text]') || []) {
    watchReminder(source);
  }

  async function copySource(source) {
    source.checkReminder?.();
    const value = source.value ?? source.textContent;
    const stillCurrent = () => {
      source.checkReminder?.();
      return value === (source.value ?? source.textContent);
    };
    const copied = await copyText(value, stillCurrent);
    if (!stillCurrent()) return 'expired';
    return copied ? 'copied' : 'failed';
  }

  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-copy-target]');
    if (!button || button.disabled) return;
    const source = document.getElementById(button.dataset.copyTarget);
    if (!source) return;
    const status = button.dataset.copyStatus && document.getElementById(button.dataset.copyStatus);
    const original = button.innerHTML;
    button.disabled = true;
    const result = await copySource(source);
    const copied = result === 'copied';
    if (!copied) {
      source.focus?.();
      source.select?.();
    }
    button.classList.toggle('btn-success', copied);
    button.textContent = copied ? '已复制' : result === 'expired' ? '请重新复制' : '请手动复制选中文字';
    if (status) {
      status.textContent = copied ? button.dataset.copySuccess || '已复制。'
        : result === 'expired' ? '复制时天气已过期。别发送刚才的内容，请重新复制。'
        : '没复制成功。请选中原文手动复制。';
    }
    window.setTimeout(() => {
      button.disabled = false;
      button.classList.remove('btn-success');
      if (button.dataset.retired === 'true') button.textContent = source.dataset.neutralLabel;
      else button.innerHTML = original;
    }, 1200);
  });

  window.CWClipboard = window.CWClipboard || {};
  window.CWClipboard.copyText = copyText;
  window.CWClipboard.copySource = copySource;
})();

(() => {
    'use strict';

    const page = document.getElementById('pairWorkbench');
    if (!page) return;

    async function submitEvent(button, eventType, meta) {
        const token = document.querySelector('meta[name="csrf-token"]')?.getAttribute('content');
        if (!token) return false;

        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        let timer;
        try {
            const timeout = new Promise(resolve => {
                timer = window.setTimeout(() => {
                    controller?.abort();
                    resolve(false);
                }, 12000);
            });
            const receipt = fetch(page.dataset.eventsUrl, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRF-Token': token},
                signal: controller?.signal,
                body: JSON.stringify({
                    event_type: eventType,
                    source: 'web',
                    pair_id: Number(button.dataset.pairId) || null,
                    member_id: Number(button.dataset.memberId) || null,
                    meta
                })
            }).then(async response => response.ok && (await response.json())?.success === true);
            // 超时后的回执不影响重试。接口成功仅表示已接收这次提交。
            return await Promise.race([receipt, timeout]);
        } catch {
            return false;
        } finally {
            window.clearTimeout(timer);
        }
    }

    async function copyReminder(button, status) {
        const details = document.getElementById(button.getAttribute('aria-controls'));
        const source = details?.querySelector('textarea');
        if (!source) {
            status.textContent = '无法读取原文，请刷新后重试';
            button.removeAttribute('aria-disabled');
            return;
        }
        let result = 'failed';
        try {
            result = window.CWClipboard?.copySource
                ? await window.CWClipboard.copySource(source)
                : await window.CWClipboard?.copyText(source.value) ? 'copied' : 'failed';
        } catch {
            // 剪贴板不可用时，保留可交给用户手动复制的同一份原文。
        }
        if (result !== 'copied') {
            details.open = true;
            status.textContent = result === 'expired' ? '复制时天气已过期。别发送刚才的内容，请重新复制。'
                : '没复制成功。请手动复制下方选中的原文。';
            button.removeAttribute('aria-disabled');
            source.focus();
            source.select();
            return;
        }

        status.textContent = '已复制。请到微信里单独发给这位老人，别发到群里。';
        button.classList.add('btn-success');
        window.setTimeout(() => {
            button.classList.remove('btn-success');
            button.removeAttribute('aria-disabled');
        }, 1200);
        // 剪贴板已写入，埋点延迟或失败均不改变用户看到的复制结果。
        void submitEvent(button, 'template_copy', {alert_kind: button.dataset.alertKind || ''});
    }

    async function submitFeedback(button, status) {
        status.textContent = '提交中…';
        const accepted = await submitEvent(button, 'feedback_submitted', {kind: button.dataset.kind});
        if (accepted) {
            status.textContent = '已提交';
            button.classList.add('btn-success');
        } else {
            status.textContent = '未收到确认，可重试';
            button.removeAttribute('aria-disabled');
        }
    }

    page.querySelectorAll('.copy-reminder, .feedback-btn').forEach(button => {
        const status = document.getElementById(button.getAttribute('aria-describedby'));
        button.addEventListener('click', () => {
            if (button.getAttribute('aria-disabled') === 'true') return;
            // 保留键盘焦点，同时拦住重复点击和连续回车。
            button.setAttribute('aria-disabled', 'true');
            return button.classList.contains('copy-reminder')
                ? copyReminder(button, status)
                : submitFeedback(button, status);
        });
    });

    // 使用服务端给出的当日截止时刻，不按浏览器时区推到明天。
    const countdowns = page.querySelectorAll('.countdown');
    function updateCountdowns() {
        const now = Date.now();
        countdowns.forEach(counter => {
            const remaining = Number(counter.dataset.deadlineMs) - now;
            if (!Number.isFinite(remaining) || remaining <= 0) {
                counter.textContent = '请刷新页面，看看最新记录。';
                return;
            }
            const minutes = Math.ceil(remaining / 60000);
            counter.textContent = `离 20:00 还有 ${Math.floor(minutes / 60)}小时${minutes % 60}分钟`;
        });
    }
    if (countdowns.length) {
        updateCountdowns();
        window.setInterval(updateCountdowns, 60000);
    }
})();

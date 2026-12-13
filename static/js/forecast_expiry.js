// 用服务器核验时刻与截止时刻的间隔，避免把手机的时区或日期当成都昌本地时间。
(function () {
    'use strict';

    function watchWeek(data, expire, host) {
        const start = Number(data.serverMs), end = Number(data.deadlineMs);
        const duration = end - start;
        if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start <= 0 ||
            duration <= 0 || duration > 86400000) {
            expire();
            return;
        }
        const perf = host.performance;
        // 连同请求和渲染已经耗去的时间保守扣除，防止慢页面在跨日后再获得一段有效期。
        const origin = perf.getEntriesByType?.('navigation')[0]?.requestStart || 0;
        let tick = perf.now(), wall = host.Date.now();
        let elapsed = Math.max(0, tick - origin);
        let timer, done = false;
        const events = [[host, 'pageshow'], [host, 'focus'], [host.document, 'visibilitychange']];
        function check() {
            if (done) return;
            host.clearTimeout(timer);
            // 休眠可能暂停单调时钟。分段累计两种时长的较大者，回拨设备时间也不会续期。
            const nextTick = perf.now(), nextWall = host.Date.now();
            elapsed += Math.max(0, nextTick - tick, nextWall - wall);
            tick = nextTick;
            wall = nextWall;
            const remaining = duration - elapsed;
            if (remaining > 0) {
                timer = host.setTimeout(check, Math.ceil(remaining));
                return;
            }
            done = true;
            for (const [node, type] of events) node.removeEventListener(type, check);
            expire();
        }
        for (const [node, type] of events) node.addEventListener(type, check);
        check();
        return check;
    }

    function retireWeek(root, template) {
        const top = root.querySelector('.wp-top');
        const family = root.querySelector('aside > details');
        const active = document.activeElement;
        const moveFocus = (root.contains(active) && !top.contains(active) && !family?.contains(active)) ||
            active?.closest('.yl-metric-popover');
        // 指标浮层挂在页面正文上，移除旧卡片之前一并关闭。
        const buttons = root.querySelectorAll('[data-metric-info]');
        for (const button of buttons) {
            const id = button.getAttribute('aria-describedby');
            const panel = id && document.getElementById(id);
            if (panel?.classList?.contains('yl-metric-popover')) panel.hidden = true;
        }
        top.querySelector('#wp-clock')?.remove();
        for (const node of Array.from(root.children)) {
            if (node !== top) node.remove();
        }
        root.append(template.content.cloneNode(true));
        if (family) root.append(family);
        if (moveFocus) root.querySelector('.wp-button').focus();
        for (const button of buttons) window.bootstrap?.Popover?.getInstance?.(button)?.hide();
    }

    // 只撤下依赖过期资料的区域，保留操作对象、短码入口、确认、求助和直接电话。
    function retireFamily(root, host) {
        root.dataset.retired = 'true';
        const fallback = root.dataset.neutralMessage;
        let focused = false;
        for (const block of root.querySelectorAll('[data-family-current]')) {
            if (block.contains(host.document.activeElement)) focused = true;
            for (const trigger of block.querySelectorAll('[aria-describedby]')) {
                const panel = host.document.getElementById(trigger.getAttribute('aria-describedby'));
                if (panel?.classList?.contains('yl-metric-popover')) panel.hidden = true;
                host.bootstrap?.Popover?.getInstance?.(trigger)?.hide();
            }
            block.remove();
        }
        for (const note of root.querySelectorAll('[data-family-expired]')) {
            note.hidden = false;
            if (focused) note.focus();
        }
        for (const block of root.querySelectorAll('[data-weather-current]')) block.remove();
        if (!fallback) return;
        for (const btn of root.querySelectorAll('[data-family-copy]')) {
            btn.dataset.message = fallback;
            btn.dataset.alertKind = '';
            btn.textContent = root.dataset.expiredLabel || '复制行动链接说明';
            btn.disabled = false;
        }
        for (const box of root.querySelectorAll('[data-family-message]')) {
            box.textContent = fallback;
            box.value = fallback;
        }
    }

    function watchFamily(root, host) {
        const check = watchWeek(root.dataset, () => retireFamily(root, host), host);
        // 网页恢复时，时钟回调和点击的先后顺序不固定。始终在复制之前重新核对。
        if (check) {
            root.addEventListener('click', check, true);
            host.addEventListener('beforeprint', check);
            root.addEventListener('copy', function (event) {
                check();
                if (root.dataset.retired === 'true' && event.target.closest?.('[data-family-message]')) {
                    event.preventDefault();
                    if (event.clipboardData) event.clipboardData.setData('text/plain', root.dataset.neutralMessage);
                }
            }, true);
        }
        for (const btn of root.querySelectorAll('[data-family-copy]')) {
            btn.disabled = false;
            if (!btn.dataset.target) continue;
            const node = host.document.getElementById(btn.dataset.target);
            if (!node || !root.contains(node)) { btn.disabled = true; continue; }
            const label = btn.textContent.trim();
            let pending = false;
            btn.addEventListener('click', async () => {
                if (pending) return;
                pending = true;
                const original = node.value;
                let copied = false;
                try {
                    if (host.CWClipboard?.copyText) {
                        copied = await host.CWClipboard.copyText(original);
                    } else {
                        node.select();
                        copied = host.document.execCommand('copy');
                    }
                } catch (_) { copied = false; }
                if (check) check();
                btn.textContent = original !== node.value ? '原天气已到期，请重新复制' :
                    copied ? '已复制' : '未能确认复制，请手动复制';
                if (!copied) node.select();
                host.setTimeout(() => {
                    btn.textContent = root.dataset.retired === 'true' ? root.dataset.expiredLabel : label;
                    pending = false;
                }, 2200);
            });
        }
        const print = root.querySelector('#printAnnounce');
        if (print) print.addEventListener('click', () => {
            if (check) check();
            if (root.dataset.retired !== 'true') host.print();
        });
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {watchWeek, watchFamily, retireFamily};
    } else {
        for (const scope of document.querySelectorAll('[data-family-clock]')) watchFamily(scope, window);
        const root = document.querySelector('.week-plan');
        const template = document.getElementById('wp-expired');
        if (root && template) watchWeek(template.dataset, () => retireWeek(root, template), window);
    }
})();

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

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {watchWeek};
    } else {
        const root = document.querySelector('.week-plan');
        const template = document.getElementById('wp-expired');
        if (root && template) watchWeek(template.dataset, () => retireWeek(root, template), window);
    }
})();

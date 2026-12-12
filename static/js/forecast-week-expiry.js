/* 首页和七日页按同批最早期限收起旧预报，不改动单独获取的小时预报。 */
(function () {
    'use strict';

    const HOUR = 3600000;

    function beijingStamp(raw) {
        if (typeof raw !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+08:00$/.test(raw)) return NaN;
        const ms = Date.parse(raw);
        return Number.isFinite(ms) && new Date(ms + 8 * HOUR).toISOString().slice(0, 23) === raw.slice(0, 23)
            ? ms : NaN;
    }

    function attach(root) {
        const panel = root.querySelector('[data-week-body]');
        const notice = root.querySelector('[data-week-status]');
        if (!panel || !notice) return;
        const checked = beijingStamp(root.dataset.checkedAt);
        const expires = beijingStamp(root.dataset.expiresAt);
        const midnight = (Math.floor((checked + 8 * HOUR) / (24 * HOUR)) + 1) * 24 * HOUR - 8 * HOUR;
        const first = Date.now();
        const tick = performance.now();
        let last = checked;
        let timer;
        let ended = false, suspended = false;

        function stop() {
            ended = true;
            panel.hidden = true;
            panel.replaceChildren();
            notice.textContent = '请重新查看七日天气。预报已到复查时间，或设备时间尚未核实。';
            notice.hidden = false;
        }

        function check() {
            if (ended || suspended) return;
            window.clearTimeout(timer);
            const now = Date.now();
            // 系统时间和页面经过的时长分别计时，调慢设备时钟不能延长这批预报的寿命。
            const elapsed = performance.now() - tick;
            const left = expires - Math.max(now, first + elapsed);
            if (!(now >= last && elapsed >= 0 && left > 0)) {
                stop();
                return;
            }
            last = now;
            timer = window.setTimeout(check, Math.min(left, 60000));
            notice.hidden = true;
            panel.hidden = false;
        }

        if (!(expires > checked && expires <= checked + 12 * HOUR && expires <= midnight)) {
            stop();
            return;
        }

        // 从浏览器返回、切回前台或点击小时预报时，不能等后台暂停的计时器先执行。
        window.addEventListener('pagehide', () => {
            // 部分浏览器在 pagehide 之后才触发 visibilitychange，返回前不能重新展开。
            suspended = true;
            window.clearTimeout(timer);
            panel.hidden = true;
        });
        window.addEventListener('pageshow', () => {
            suspended = false;
            check();
        });
        window.addEventListener('focus', check);
        document.addEventListener('visibilitychange', check);
        document.addEventListener('click', check, true);
        check();
    }

    document.querySelectorAll('[data-forecast-week]').forEach(attach);
})();

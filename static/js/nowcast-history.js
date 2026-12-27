// 历史回溯页单独查询都昌县公共点。历史筛选条件和个人信息不进入预报请求。
(() => {
    'use strict';
    const panel = document.getElementById('historyNowcast');
    if (!panel) return;
    const list = panel.querySelector('ol');
    const status = panel.querySelector('[role="status"]');
    const retry = panel.querySelector('button');
    const hour = 3600000;
    const unavailable = '暂时无法核对降水概率，请稍后重查。';
    const expired = '这组降水预报已过期，请重新查询。';
    let timer, pending, deadline;

    function stamp(value) {
        // 服务端返回明确的北京时间或 UTC。禁止浏览器按本机时区猜测。
        if (typeof value !== 'string' ||
            !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00|\+08:00)$/.test(value)) return NaN;
        const instant = Date.parse(value.replace(/(\.\d{3})\d+/, '$1'));
        if (!Number.isFinite(instant)) return NaN;
        const offset = value.endsWith('+08:00') ? 8 * hour : 0;
        // 部分浏览器会把 2 月 30 日自动滚入 3 月。
        return new Date(instant + offset).toISOString().slice(0, 19) === value.slice(0, 19) ? instant : NaN;
    }

    function check(payload) {
        const data = payload?.data;
        if (payload?.success !== true || data?.available !== true || data.source !== 'Open-Meteo' ||
            data.product !== 'hourly_forecast' || data.location !== '都昌县' || data.timezone !== 'Asia/Shanghai' ||
            data.update_time_kind !== 'retrieved' || data.units?.precipitation_probability !== '%' ||
            !Array.isArray(data.timeline) || data.timeline.length !== 6) return null;
        const served = stamp(payload.served_at);
        const fetched = stamp(data.fetched_at);
        const expires = stamp(data.expires_at);
        const origin = Math.floor(fetched / hour) * hour;
        if (!(fetched <= served && served < expires && expires <= origin + hour && expires - fetched <= hour / 2)) {
            return null;
        }
        for (const [index, row] of data.timeline.entries()) {
            const probability = row?.precipitation_probability;
            if (!Number.isFinite(probability) || probability < 0 || probability > 100 ||
                stamp(row.time) !== origin + index * hour || stamp(row.end) !== origin + (index + 1) * hour) return null;
        }
        return {served, fetched, expires, rows: data.timeline};
    }

    function localTime(at) {
        const iso = new Date(at + 8 * hour).toISOString();
        return iso.slice(5, 10).replace('-', '/') + ' ' + iso.slice(11, 16);
    }

    function periodText(start, end, separator) {
        const from = localTime(start);
        const until = localTime(end);
        return from + separator + (from.slice(0, 5) === until.slice(0, 5) ? until.slice(6) : until);
    }

    function draw(entry) {
        const item = document.createElement('li');
        const period = document.createElement('span');
        period.textContent = periodText(stamp(entry.time), stamp(entry.end), ' 至 ');
        const label = document.createElement('strong');
        // 按原概率显示，不把 39.99% 舍入成 40%，也不把缺测当作零降水。
        label.textContent = entry.precipitation_probability + '%';
        const bar = document.createElement('progress');
        bar.max = 100;
        bar.value = entry.precipitation_probability;
        bar.setAttribute('aria-hidden', 'true');
        item.append(period, label, bar);
        return item;
    }

    function clear(message) {
        clearTimeout(timer);
        pending?.abort();
        pending = null;
        deadline = null;
        retry.disabled = false;
        list.hidden = true;
        list.replaceChildren();
        status.textContent = message;
    }

    function recheck() {
        if (!deadline) return;
        // 用服务端时钟和请求开始后的总经过时间，纳入传输、系统休眠及设备调时。
        const elapsed = Math.max(0, performance.now() - deadline.started, Date.now() - deadline.wall);
        const remaining = deadline.ttl - elapsed;
        if (!(remaining > 0)) {
            clear(expired);
            return;
        }
        clearTimeout(timer);
        timer = setTimeout(recheck, Math.ceil(remaining));
    }

    async function load() {
        clear('正在核对逐小时降水概率…');
        if (typeof AbortController !== 'function') return clear(unavailable);
        retry.disabled = true;
        const request = new AbortController();
        pending = request;
        const started = performance.now();
        const wall = Date.now();
        timer = setTimeout(() => clear(unavailable), 15000);
        try {
            const response = await fetch(panel.dataset.endpoint, {
                cache: 'no-store', mode: 'same-origin', redirect: 'error',
                referrerPolicy: 'no-referrer', signal: request.signal,
            });
            const data = response.ok ? check(await response.json()) : null;
            if (pending !== request) return;
            if (!data) return clear(unavailable);
            pending = null;
            retry.disabled = false;
            deadline = {request, started, wall, ttl: data.expires - data.served};
            recheck();
            if (!deadline) return;
            status.textContent = periodText(data.fetched, data.expires, ' 获取，') + ' 到期。';
            list.replaceChildren(...data.rows.map(draw));
            list.hidden = false;
        } catch {
            if (pending === request || deadline?.request === request) clear(unavailable);
        }
    }

    retry.hidden = false;
    retry.addEventListener('click', load);
    document.addEventListener('visibilitychange', recheck);
    window.addEventListener('pagehide', () => clear('重新打开页面后，请重查逐小时预报。'));
    window.addEventListener('pageshow', event => {
        if (event.persisted) clear('页面已从缓存恢复，请重查逐小时预报。');
    });
    load();
})();

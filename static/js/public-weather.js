/* 公开县级天气：地点只保存在本机；缺测不能显示安全结论。 */
document.addEventListener('DOMContentLoaded', () => {
    const form = document.querySelector('[data-public-location-form]');
    const field = document.querySelector('[data-public-location]');
    const storageKey = 'public_weather_county';
    if (form && field) {
        try {
            const url = new URL(window.location.href);
            const saved = localStorage.getItem(storageKey);
            if (!url.searchParams.has('location') && saved && saved.length <= 100 && saved !== field.value) {
                url.searchParams.set('location', saved);
                window.location.replace(url.toString());
                return;
            }
            // 以服务器校验后的县名覆盖不可识别的查询，避免反复重定向。
            localStorage.setItem(storageKey, field.value);
        } catch (_) { /* 禁用本地存储时仍可按查询参数浏览。 */ }
        form.addEventListener('submit', () => {
            try { localStorage.setItem(storageKey, field.value.trim()); } catch (_) { /* 无存储也能提交。 */ }
        });
    }
});

// 页面长时间打开时，已过期的预警和天气按各自期限收起，不把过期当成解除。
document.addEventListener('DOMContentLoaded', () => {
    const form = document.querySelector('[data-weather-checked]');
    if (!form) return;
    const checked = Number(form.dataset.weatherChecked);
    const loaded = Date.now();
    const elapsed = () => Math.max(0, Date.now() - loaded, performance.now());
    const deadlines = [
        ...Array.from(document.querySelectorAll('[data-weather-until]'), element => ({
            element, deadline: Date.parse(element.dataset.weatherUntil), notice: '[data-weather-expired]',
        })),
        ...Array.from(document.querySelectorAll('[data-official-until]'), element => ({
            element, deadline: Number(element.dataset.officialUntil), notice: '[data-official-expired]',
        })),
    ];
    let timer;
    const refresh = () => {
        clearTimeout(timer);
        const now = checked + elapsed();
        let next = Infinity;
        for (const {element, deadline, notice} of deadlines) {
            if (element.hidden) continue;
            if (!Number.isFinite(now) || !Number.isFinite(deadline) || now >= deadline) {
                element.hidden = true;
                const message = document.querySelector(notice);
                if (message) message.hidden = false;
            } else {
                next = Math.min(next, deadline - now);
            }
        }
        if (Number.isFinite(next)) timer = setTimeout(refresh, Math.min(next, 3600000));
    };
    refresh();
    window.addEventListener('pageshow', refresh);
    document.addEventListener('visibilitychange', refresh);
});

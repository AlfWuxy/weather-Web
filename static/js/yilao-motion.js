/* 宜老天气通 · 轻动效初始化 */
(function () {
    'use strict';

    function onReady(callback) {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', callback);
        } else {
            callback();
        }
    }

    function safeStorageGet(key) {
        try {
            return window.localStorage.getItem(key);
        } catch (_err) {
            return null;
        }
    }

    function safeStorageSet(key, value) {
        try {
            window.localStorage.setItem(key, value);
        } catch (_err) {
            // 本地存储不可用时,只影响偏好持久化。
        }
    }

    function normalizeMotion(value) {
        const tokens = String(value || '')
            .split(/\s+/)
            .filter(token => /^m[1-5]$/.test(token));
        return Array.from(new Set(tokens)).join(' ');
    }

    function initMotionState(body) {
        const params = new URLSearchParams(window.location.search);
        const fromUrl = normalizeMotion(params.get('motion'));
        const fromStorage = normalizeMotion(safeStorageGet('motion'));
        const fromMarkup = normalizeMotion(body.getAttribute('data-motion'));
        const motion = fromUrl || fromStorage || fromMarkup || 'm1 m2 m4 m5';

        body.setAttribute('data-motion', motion);
        if (fromUrl) {
            safeStorageSet('motion', fromUrl);
        }

        window.setMotion = function (combo) {
            const next = normalizeMotion(combo) || 'm1 m2 m4 m5';
            body.setAttribute('data-motion', next);
            safeStorageSet('motion', next);
        };
    }

    function initEntranceMotion(body, animate) {
        // 整个标题入场，保留行内强调、链接、朗读顺序和自然换行。
        document.querySelectorAll('[data-words]').forEach(el => el.classList.add('yl-fade-up'));

        const selector = '.yl-fade-up, .yl-section, .narrative-step, [data-animate-in]';
        const sections = document.querySelectorAll(selector);
        let observer = null;

        function reveal(el) {
            el.classList.add('in-view');
            if (observer) observer.unobserve(el);
        }

        function revealAll() {
            sections.forEach(reveal);
            if (observer) observer.disconnect();
        }

        function revealFocusedAncestors(target) {
            for (let el = target; el && el !== body; el = el.parentElement) {
                if (el.matches && el.matches(selector)) reveal(el);
            }
        }

        if (animate) {
            observer = new window.IntersectionObserver(entries => {
                entries.forEach(entry => {
                    if (entry.isIntersecting) reveal(entry.target);
                });
            }, { rootMargin: '0px 0px -8% 0px', threshold: 0.05 });

            const height = window.innerHeight || document.documentElement.clientHeight;
            const width = window.innerWidth || document.documentElement.clientWidth;
            sections.forEach(el => {
                const rect = el.getBoundingClientRect();
                if (rect.bottom > 0 && rect.top < height && rect.right > 0 && rect.left < width) {
                    reveal(el);
                } else {
                    observer.observe(el);
                }
            });
        } else {
            revealAll();
        }

        body.addEventListener('focusin', event => revealFocusedAncestors(event.target));
        revealFocusedAncestors(document.activeElement);
        // 先展开首屏和已有焦点，再允许样式隐藏待滚入的内容。
        body.classList.add('motion-ready');
        return revealAll;
    }

    function initCountUp(animate) {
        const pending = new Set();

        document.querySelectorAll('.yl-count[data-target]').forEach(el => {
            const target = Number.parseFloat(el.dataset.target);
            if (!Number.isFinite(target)) return;

            const decimals = Number.parseInt(el.dataset.decimals || '0', 10);
            const duration = Math.max(120, Number.parseInt(el.dataset.duration || '900', 10));

            function render(value) {
                el.textContent = decimals > 0 ? value.toFixed(decimals) : String(Math.round(value));
            }

            if (!animate) {
                render(target);
                return;
            }

            let frame = null;
            const observer = new window.IntersectionObserver(entries => {
                if (!pending.has(finish) || !entries.some(entry => entry.isIntersecting)) return;
                observer.disconnect();
                const start = performance.now();

                function tick(now) {
                    const progress = Math.min(1, (now - start) / duration);
                    if (progress < 1) {
                        render(target * (1 - Math.pow(1 - progress, 3)));
                        frame = window.requestAnimationFrame(tick);
                    } else {
                        finish();
                    }
                }
                frame = window.requestAnimationFrame(tick);
            }, { threshold: 0.1 });

            function finish() {
                observer.disconnect();
                if (frame !== null) window.cancelAnimationFrame(frame);
                pending.delete(finish);
                render(target);
            }

            pending.add(finish);
            observer.observe(el);
        });

        // 偏好切换时，等待入场和已开始滚动的数字都立即显示最终值。
        return () => pending.forEach(finish => finish());
    }

    onReady(function () {
        const body = document.body;
        if (!body) return;

        initMotionState(body);
        const preference = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');
        const animate = typeof window.IntersectionObserver === 'function' && !(preference && preference.matches);
        const revealAll = initEntranceMotion(body, animate);
        const finishCounters = initCountUp(animate);

        if (animate && preference) {
            const onChange = event => {
                if (event.matches) {
                    revealAll();
                    finishCounters();
                }
            };
            if (preference.addEventListener) {
                preference.addEventListener('change', onChange);
            } else if (preference.addListener) {
                // 兼容旧版 Safari 的媒体查询监听接口。
                preference.addListener(onChange);
            }
        }
    });
})();

/* ========================================================================
   yilao-data-fx.js
   数据强调动效 —— 三种模式的运行时
   引入后自动初始化计数、对比条和仪表盘；数据更新通过对应方法触发
   ======================================================================== */

(function (global) {
    'use strict';

    // ==================== 工具 ====================

    function easeOutCubic(t) { return 1 - Math.pow(1 - t, 3); }

    // 只登记尚未执行的帧，完成或替换时立即释放相应节点。
    const activeFrames = new Map();
    const activeTimedEffects = new Set();
    let motionPreference;
    function prefersReducedMotion() {
        if (!motionPreference && window.matchMedia) {
            motionPreference = window.matchMedia('(prefers-reduced-motion: reduce)');
            if (motionPreference.addEventListener) {
                motionPreference.addEventListener('change', revealPending);
            } else if (motionPreference.addListener) {
                motionPreference.addListener(revealPending);
            }
        }
        return Boolean(motionPreference && motionPreference.matches);
    }

    function renderNumber(el, value, decimals) {
        const factor = Math.pow(10, decimals);
        el.textContent = (Math.round(value * factor) / factor).toFixed(decimals);
    }

    function cancelFrame(el) {
        const frame = activeFrames.get(el);
        if (!frame) return;
        cancelAnimationFrame(frame.id);
        activeFrames.delete(el);
    }

    function nextFrame(el, draw, finish = draw) {
        cancelFrame(el);
        if (prefersReducedMotion()) {
            finish();
            return;
        }
        const frame = { finish };
        frame.id = requestAnimationFrame(now => {
            if (activeFrames.get(el) !== frame) return;
            activeFrames.delete(el);
            draw(now);
        });
        activeFrames.set(el, frame);
    }

    // 同一组件只保留本次更新的延迟效果，系统减少动态时立即收束。
    function delayedEffects(settle) {
        const timers = new Set();
        function cancel() {
            timers.forEach(id => clearTimeout(id));
            timers.clear();
            activeTimedEffects.delete(finish);
        }
        function finish() {
            cancel();
            settle();
        }
        function after(delay, callback) {
            const id = setTimeout(() => {
                if (!timers.delete(id)) return;
                if (!timers.size) activeTimedEffects.delete(finish);
                callback();
            }, delay);
            timers.add(id);
            activeTimedEffects.add(finish);
        }
        return { cancel, after };
    }

    function animateNumber(el, from, to, opts) {
        opts = opts || {};
        const duration = opts.duration || 900;
        const decimals = opts.decimals || 0;
        if (activeFrames.has(el)) {
            const visible = parseFloat(el.textContent);
            if (Number.isFinite(visible)) from = visible;
        }
        function finish() {
            renderNumber(el, to, decimals);
            if (opts.onDone) opts.onDone();
        }
        const start = performance.now();

        function step(now) {
            const t = Math.min((now - start) / duration, 1);
            if (t < 1) {
                renderNumber(el, from + (to - from) * easeOutCubic(t), decimals);
                nextFrame(el, step, finish);
            } else {
                finish();
            }
        }
        nextFrame(el, step, finish);
    }

    // ==================== A · COUNTER ====================
    // <div class="fx-counter" data-fx="counter" data-value="1280" data-decimals="0" data-suffix="位">
    //   <span class="fx-num">0</span><span class="fx-unit">位</span>
    //   <span class="fx-delta"></span>
    // </div>

    function initCounter(el) {
        const num = el.querySelector('.fx-num');
        const delta = el.querySelector('.fx-delta');
        const target = parseFloat(el.dataset.value || '0');
        const decimals = parseInt(el.dataset.decimals || '0', 10);
        const startVal = parseFloat(el.dataset.start || '0');
        const effects = delayedEffects(() => {
            num.classList.remove('fx-jump', 'fx-highlight');
            el.classList.remove('fx-flashing');
        });

        // 入场:从 start → target
        animateNumber(num, startVal, target, { duration: 1200, decimals });

        // API: 更新值
        el._fxUpdate = function (newValue, options) {
            effects.cancel();
            options = options || {};
            const oldValue = parseFloat(el.dataset.value || '0');
            const newVal = parseFloat(newValue);
            const diff = newVal - oldValue;
            el.dataset.value = newVal;
            const reduceMotion = prefersReducedMotion();

            animateNumber(num, oldValue, newVal, { duration: 900, decimals });

            // 数字跳动 + 高亮
            num.classList.remove('fx-jump', 'fx-highlight');
            if (!reduceMotion) {
                void num.offsetWidth;
                num.classList.add('fx-jump', 'fx-highlight');
                effects.after(500, () => num.classList.remove('fx-jump'));
                effects.after(1400, () => num.classList.remove('fx-highlight'));
            }

            // 闪光
            el.classList.remove('fx-flashing');
            if (!reduceMotion) {
                void el.offsetWidth;
                el.classList.add('fx-flashing');
                effects.after(700, () => el.classList.remove('fx-flashing'));
            }

            // 差值徽章
            if (delta && Math.abs(diff) > 0.001) {
                const cls = options.invertColor
                    ? (diff > 0 ? 'down' : 'up')   // 用于"风险下降是好事"反转色
                    : (diff > 0 ? 'up' : 'down');
                const sign = diff > 0 ? '↑ +' : '↓ ';
                const unit = options.unit || el.dataset.deltaUnit || '';
                delta.textContent = sign + (diff > 0 ? diff : -diff).toFixed(decimals) + unit;
                delta.classList.remove('up', 'down', 'neutral', 'show');
                delta.classList.add(cls);
                if (!reduceMotion) void delta.offsetWidth;
                delta.classList.add('show');
            }
            if (!reduceMotion && delta && delta.classList.contains('show')) {
                effects.after(2400, () => delta.classList.remove('show'));
            }
        };
    }

    // ==================== B · BAR COMPARE ====================
    // <div class="fx-bar" data-fx="bar-compare" data-value="42" data-level="mid">
    //   <div class="fx-bar-track">
    //     <div class="fx-bar-ghost"></div>
    //     <div class="fx-bar-fill" data-level="mid" style="width:42%"></div>
    //   </div>
    //   <div class="fx-bar-hint"></div>
    // </div>

    function initBar(el) {
        const ghost = el.querySelector('.fx-bar-ghost');
        const fill  = el.querySelector('.fx-bar-fill');
        const hint  = el.querySelector('.fx-bar-hint');
        const initVal = parseFloat(el.dataset.value || '0');
        let showHintOnReduce = false;
        const effects = delayedEffects(() => {
            if (ghost) ghost.classList.remove('show', 'fading');
            if (hint && showHintOnReduce) hint.classList.add('show');
        });

        // 入场动画:从 0 长到 initVal
        if (prefersReducedMotion()) {
            fill.style.width = initVal + '%';
        } else {
            fill.style.width = '0%';
            nextFrame(fill, () => {
                fill.style.width = initVal + '%';
            });
        }

        el._fxUpdate = function (newValue, options) {
            effects.cancel();
            options = options || {};
            const oldVal = parseFloat(el.dataset.value || '0');
            const newVal = parseFloat(newValue);
            const newLevel = options.level || el.dataset.level;
            const reduceMotion = prefersReducedMotion();

            if (reduceMotion && ghost) ghost.classList.remove('show', 'fading');

            // 残影
            if (ghost && !reduceMotion) {
                ghost.style.transition = 'none';
                ghost.style.width = oldVal + '%';
                ghost.classList.remove('fading');
                ghost.classList.add('show');
                nextFrame(ghost, () => {
                    ghost.style.transition = '';
                });
            }

            // 新条延伸
            nextFrame(fill, () => {
                fill.style.width = newVal + '%';
                if (newLevel) fill.dataset.level = newLevel;
            });

            // 数字徽章
            if (hint) {
                const diff = newVal - oldVal;
                const changed = Math.abs(diff) > 0.01;
                showHintOnReduce = changed || hint.classList.contains('show');
                if (changed) {
                    const sign = diff > 0 ? '+' : '';
                    hint.textContent = sign + diff.toFixed(0);
                    hint.style.left = ((oldVal + newVal) / 2) + '%';
                    hint.classList.remove('down', 'show');
                    if (diff < 0) hint.classList.add('down');
                    if (reduceMotion) {
                        hint.classList.add('show');
                    } else {
                        void hint.offsetWidth;
                        effects.after(250, () => hint.classList.add('show'));
                    }
                }
                if (!reduceMotion && showHintOnReduce) {
                    effects.after(2800, () => hint.classList.remove('show'));
                }
            }

            // 残影淡出
            if (ghost && !reduceMotion) {
                effects.after(1800, () => ghost.classList.add('fading'));
            }

            el.dataset.value = newVal;
            if (newLevel) el.dataset.level = newLevel;
        };
    }

    // ==================== C · GAUGE ====================
    // <div class="fx-gauge" data-fx="gauge" data-value="42">
    //   <svg viewBox="0 0 200 130">…three arcs + needle…</svg>
    //   <div class="fx-gauge-value">42</div>
    //   <div class="fx-gauge-label">综合风险</div>
    // </div>
    // <div class="fx-level-tag mid">中风险</div>
    // 通过 data-fx-gauge-tag="<gaugeId>" 绑定外部等级标签

    function levelOf(score) {
        if (score < 40) return { key: 'low',  name: '低风险' };
        if (score < 70) return { key: 'mid',  name: '中风险' };
        return { key: 'high', name: '高风险' };
    }

    function angleOf(score) {
        return -120 + (score / 100) * 240;
    }

    function initGauge(el) {
        const needle = el.querySelector('.fx-gauge-needle');
        const numEl  = el.querySelector('.fx-gauge-value');
        const initScore = parseFloat(el.dataset.value || '0');
        const arcs = {
            low:  el.querySelector('[data-arc="low"]'),
            mid:  el.querySelector('[data-arc="mid"]'),
            high: el.querySelector('[data-arc="high"]')
        };
        const tagWrap = el.id ? document.querySelector('[data-fx-gauge-tag="' + el.id + '"]') : null;
        function showLevel(level, changing = false) {
            if (tagWrap) {
                tagWrap.innerHTML = '<span class="fx-level-tag ' + level.key + (changing ? ' fx-changing' : '') +
                    '">' + level.name + '</span>';
            }
        }
        function clearArcs() {
            Object.values(arcs).forEach(arc => arc && arc.classList.remove('fx-active'));
        }
        const effects = delayedEffects(() => {
            clearArcs();
            showLevel(levelOf(parseFloat(el.dataset.value || '0')));
        });
        const reduceMotion = prefersReducedMotion();

        // 入场
        if (needle) {
            needle.style.transition = 'none';
            if (reduceMotion) {
                needle.style.transform = `rotate(${angleOf(initScore)}deg)`;
            } else {
                needle.style.transform = `rotate(${angleOf(0)}deg)`;
                nextFrame(needle, () => {
                    needle.style.transition = '';
                    needle.style.transform = `rotate(${angleOf(initScore)}deg)`;
                });
            }
        }
        if (numEl) animateNumber(numEl, 0, initScore, { duration: 1300 });

        const lv = levelOf(initScore);
        if (arcs[lv.key] && !reduceMotion) {
            effects.after(1300, () => arcs[lv.key].classList.add('fx-active'));
            effects.after(4500, () => arcs[lv.key].classList.remove('fx-active'));
        }

        el._fxUpdate = function (newScore) {
            effects.cancel();
            const old = parseFloat(el.dataset.value || '0');
            const nv = parseFloat(newScore);
            el.dataset.value = nv;
            const reduceUpdateMotion = prefersReducedMotion();

            if (needle) {
                if (activeFrames.has(needle)) {
                    cancelFrame(needle);
                    needle.style.transition = '';
                }
                needle.style.transform = `rotate(${angleOf(nv)}deg)`;
            }
            if (numEl)  animateNumber(numEl, old, nv, { duration: 1300 });

            // 弧线脉冲
            const lvNew = levelOf(nv);
            const lvOld = levelOf(old);
            clearArcs();
            const arc = arcs[lvNew.key];
            if (arc && !reduceUpdateMotion) {
                effects.after(600, () => arc.classList.add('fx-active'));
                effects.after(4000, () => arc.classList.remove('fx-active'));
            }

            // 等级标签
            if (tagWrap) {
                if (reduceUpdateMotion) {
                    showLevel(lvNew);
                    return;
                }
                if (lvNew.key !== lvOld.key) {
                    tagWrap.innerHTML =
                        '<span class="fx-level-jump">' +
                        '  <span class="fx-from-tag fx-level-tag ' + lvOld.key + '">' + lvOld.name + '</span>' +
                        '  <span class="fx-arrow">→</span>' +
                        '  <span class="fx-to-tag fx-level-tag ' + lvNew.key + '">' + lvNew.name + '</span>' +
                        '</span>';
                    effects.after(2400, () => showLevel(lvNew, true));
                    effects.after(3000, () => {
                        const tag = tagWrap.querySelector('.fx-level-tag');
                        if (tag) tag.classList.remove('fx-changing');
                    });
                } else {
                    if (tagWrap.querySelector('.fx-level-jump')) showLevel(lvNew);
                    const tag = tagWrap.querySelector('.fx-level-tag');
                    if (tag) {
                        tag.classList.add('fx-changing');
                        effects.after(600, () => tag.classList.remove('fx-changing'));
                    }
                }
            }
        };
    }

    // ==================== 自动初始化 ====================

    const widgets = new Map([
        ['counter', initCounter], ['bar-compare', initBar], ['gauge', initGauge],
    ]);
    const selector = Array.from(widgets.keys(), kind => '[data-fx="' + kind + '"]').join(', ');
    const pending = new WeakSet();
    let observer;

    function revealPending(change) {
        if (!change.matches) return;
        activeFrames.forEach((frame, el) => {
            cancelFrame(el);
            frame.finish();
        });
        activeTimedEffects.forEach(finish => finish());
        // 只处理当前页面中已排队的组件，无需长期保留节点列表。
        document.querySelectorAll(selector).forEach(el => {
            if (pending.has(el)) bootstrap(el);
        });
    }

    function bootstrap(el) {
        if (pending.delete(el)) observer.unobserve(el);
        if (el._fxInit) return;
        el._fxInit = true;
        const init = widgets.get(el.dataset.fx);
        try {
            if (init) init(el);
        } catch (e) {
            console.warn('[yilao-data-fx] init failed for', el, e);
        }
    }

    function initAll(root) {
        const elements = (root || document).querySelectorAll(selector);
        if (!elements.length) return;
        if (!('IntersectionObserver' in window) || prefersReducedMotion()) {
            elements.forEach(bootstrap);
            return;
        }
        elements.forEach(el => {
            if (el._fxInit || pending.has(el)) return;
            if (!observer) {
                observer = new IntersectionObserver(entries => {
                    entries.forEach(entry => {
                        if (entry.isIntersecting) bootstrap(entry.target);
                    });
                }, { threshold: 0.15 });
            }
            pending.add(el);
            observer.observe(el);
        });
    }

    // ==================== 公开 API ====================

    const YL = {
        initAll: initAll,
        update: function (selectorOrEl, newValue, options) {
            const el = typeof selectorOrEl === 'string' ? document.querySelector(selectorOrEl) : selectorOrEl;
            if (el && el._fxUpdate) el._fxUpdate(newValue, options);
        },
        rebind: initAll,
    };

    global.YilaoFx = YL;

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => initAll());
    } else {
        initAll();
    }
})(window);

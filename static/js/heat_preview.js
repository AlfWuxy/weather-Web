/* 两个页面都用服务端按未舍入分数算出的分档。浏览器只选择预览，不更改提示和记录。 */
(function () {
    'use strict';
    const root = document.getElementById('heatRiskAdjust');
    if (!root) return;
    const badge = document.getElementById('heatAdjustedBadge');
    const options = root.querySelectorAll('[data-heat-adjust]');
    const styles = {
        low: ['低风险', 'bg-success'],
        medium: ['中风险', 'bg-warning text-dark'],
        high: ['高风险', 'bg-danger'],
        extreme: ['极高', 'bg-dark']
    };
    let levels;
    try { levels = JSON.parse(root.dataset.heatPreview); } catch (_) { return; }
    const storageKey = 'heat_threshold_adjust';
    function preview(value) {
        const level = levels?.[value];
        if (!badge || !Object.prototype.hasOwnProperty.call(styles, level)) return;
        const [label, style] = styles[level];
        badge.textContent = '预览 ' + label;
        badge.className = 'badge ' + style;
    }
    let selected = '0';
    try {
        const saved = localStorage.getItem(storageKey);
        if (['-0.1', '0', '0.1'].includes(saved)) selected = saved;
    } catch (_) { /* 浏览器禁用本机存储时仍可临时预览。 */ }
    for (const option of options) {
        option.checked = option.value === selected;
        option.addEventListener('change', () => {
            preview(option.value);
            try { localStorage.setItem(storageKey, option.value); } catch (_) { /* 仅本页使用。 */ }
        });
    }
    preview(selected);
})();

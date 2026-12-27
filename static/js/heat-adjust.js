(() => {
    const container = document.getElementById('heatRiskAdjust');
    if (!container) return;
    const badge = container.querySelector('#heatAdjustedBadge');
    const inputs = Array.from(container.querySelectorAll('[data-heat-adjust]'));
    const colors = {'低风险': 'bg-success', '中风险': 'bg-warning text-dark', '高风险': 'bg-danger', '极高': 'bg-dark'};
    const storageKey = 'heat_threshold_adjust';

    function show(input) {
        const level = input.dataset.level;
        input.checked = true;
        badge.textContent = '预览：' + level;
        badge.className = 'badge ' + (colors[level] || 'bg-secondary');
    }

    let saved = 0;
    try {
        saved = Number(localStorage.getItem(storageKey));
    } catch {
        // 禁用浏览器存储时仍可调整本页的展示。
    }
    const initial = inputs.find(input => Number(input.value) === saved)
        || inputs.find(input => Number(input.value) === 0);
    if (initial) show(initial);
    for (const input of inputs) {
        input.addEventListener('change', () => {
            show(input);
            try {
                localStorage.setItem(storageKey, input.value);
            } catch {
                // 保留当前页面的选择。
            }
        });
    }
})();

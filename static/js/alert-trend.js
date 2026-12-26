document.addEventListener('DOMContentLoaded', () => {
    const canvas = document.getElementById('trendChart');
    const mode = canvas?.dataset.alertTrend;
    const Chart = window.Chart;
    if (!Chart || (mode !== 'history' && mode !== 'accuracy')) return;

    // 历史页统计筛选后的全部预警，准确率页只统计可核验预警。
    const accuracy = mode === 'accuracy';
    const alpha = accuracy ? '0.10' : '0.18';
    const payload = chartPayload.trend || {};

    function dataset(label, values, borderColor, rgb) {
        return {
            label,
            data: values || [],
            borderColor,
            backgroundColor: `rgba(${rgb}, ${alpha})`,
            pointRadius: 1.8,
            tension: 0.25
        };
    }

    const datasets = [
        dataset(accuracy ? '可核验预警' : '预警数', payload.alerts, '#2563eb', '37, 99, 235'),
        dataset('命中预警', payload.hits, '#16a34a', '22, 163, 74'),
        dataset(accuracy ? '观测事件' : '实况超阈值事件', payload.events, '#dc2626', '220, 38, 38')
    ];
    if (accuracy) {
        datasets.push(dataset('被覆盖事件', payload.warned_events, '#f59e0b', '245, 158, 11'));
    }

    new Chart(canvas.getContext('2d'), {
        type: 'line',
        data: { labels: payload.labels || [], datasets },
        options: {
            maintainAspectRatio: false,
            responsive: true,
            scales: {
                y: { beginAtZero: true, ticks: { precision: 0 } },
                x: { ticks: { maxTicksLimit: 16 } }
            }
        }
    });
});

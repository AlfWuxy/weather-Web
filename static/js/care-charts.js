document.addEventListener('DOMContentLoaded', () => {
    function readJson(value) {
        try {
            return JSON.parse(value);
        } catch {
            // 单个画布的数据损坏时保留该处提示，其余画布继续绘制。
            return null;
        }
    }

    function isRecord(value) {
        return value !== null && typeof value === 'object' && !Array.isArray(value);
    }

    function draw(canvas, config) {
        const emptyState = document.getElementById(canvas.dataset.emptyState);
        const Chart = window.Chart;
        let chart;
        try {
            const context = typeof Chart === 'function' && canvas.getContext('2d');
            if (context) {
                if (emptyState) emptyState.hidden = true;
                canvas.hidden = false;
                chart = new Chart(context, config);
                if (chart.ctx !== null) return;
            }
        } catch {
            // 初始化抛错时，Chart.js 可能已登记这个画布的实例。
        }
        try {
            const partial = chart || Chart?.getChart?.(canvas);
            if (partial) partial.destroy();
        } catch {
            // 即使实例清理失败，也要恢复当前提示并继续绘制后续卡片。
        }
        canvas.hidden = true;
        if (emptyState) {
            emptyState.textContent = '图表暂不可用';
            emptyState.hidden = false;
        }
    }

    function renderRecentTrend(canvas) {
        const series = readJson(canvas.dataset.series);
        if (!Array.isArray(series) || !series.every(isRecord)) return;
        // 风险缺测时折线断开，不把缺失画成低于最低等级的零。
        const riskValues = series.map(day => [1, 2, 3, 4].includes(day.risk_value) ? day.risk_value : null);
        if (!riskValues.some(value => value !== null) && !series.some(day => day.confirmed > 0)) return;

        draw(canvas, {
            data: {
                labels: series.map(day => day.date),
                datasets: [
                    {
                        type: 'line',
                        label: '风险等级',
                        data: riskValues,
                        borderColor: '#225E82',
                        backgroundColor: 'rgba(34, 94, 130, 0.15)',
                        tension: 0.3,
                        yAxisID: 'y'
                    },
                    {
                        type: 'bar',
                        label: '已提交确认',
                        data: series.map(day => day.confirmed || 0),
                        backgroundColor: '#A74407',
                        yAxisID: 'y1'
                    }
                ]
            },
            options: {
                responsive: true,
                plugins: { legend: { position: 'top' } },
                scales: {
                    y: {
                        min: 0, max: 4,
                        ticks: {
                            stepSize: 1,
                            callback: value => ['', '低', '中', '高', '极'][value] || ''
                        }
                    },
                    y1: {
                        min: 0, max: 1, position: 'right',
                        grid: { drawOnChartArea: false },
                        ticks: {
                            stepSize: 1,
                            callback: value => value === 1 ? '已提交确认' : ''
                        }
                    }
                }
            }
        });
    }

    function renderCommunityCoverage(canvas) {
        const risk = readJson(canvas.dataset.risk);
        const confirmed = readJson(canvas.dataset.confirmed);
        if (!isRecord(risk) || !isRecord(confirmed)) return;

        const labels = ['低风险', '中风险', '高风险', '极高'];
        const totals = labels.map(label => risk[label] || 0);
        if (!totals.some(total => total > 0)) return;
        const confirmedValues = labels.map(label => confirmed[label] || 0);
        draw(canvas, {
            type: 'bar',
            data: {
                labels,
                datasets: [
                    {
                        label: '已提交确认',
                        data: confirmedValues,
                        backgroundColor: 'rgba(167, 68, 7, 0.88)'
                    },
                    {
                        label: '未提交确认',
                        data: totals.map((total, index) => Math.max(total - confirmedValues[index], 0)),
                        backgroundColor: 'rgba(107, 114, 128, 0.4)'
                    }
                ]
            },
            options: {
                responsive: true,
                plugins: { legend: { position: 'top' } },
                scales: {
                    x: { stacked: true },
                    y: { stacked: true, beginAtZero: true }
                }
            }
        });
    }

    document.querySelectorAll('canvas[data-care-chart="trend"]').forEach(renderRecentTrend);
    document.querySelectorAll('canvas[data-care-chart="coverage"]').forEach(renderCommunityCoverage);
});

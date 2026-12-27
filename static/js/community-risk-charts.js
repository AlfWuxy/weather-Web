'use strict';

// 两张图表共用页面分档；每次更新或撤权时，由创建它们的实例释放画布。
window.createCommunityRiskCharts = function createCommunityRiskCharts({heatLevels, toNumber, indexValue, formatNumber}) {
    const charts = [];

    function resetCanvas(canvas) {
        const blank = document.createElement('canvas');
        blank.id = canvas.id;
        canvas.replaceWith(blank);
    }

    function destroy(chart) {
        try {
            chart.destroy();
            return true;
        } catch {
            // 插件可在销毁前中断。清空实例公开的数据及原数组，随后撤下画布。
            const data = chart.data;
            if (data?.datasets) {
                for (const dataset of data.datasets) dataset.data.length = 0;
                data.datasets.length = 0;
                if (data.labels) data.labels.length = 0;
            }
            try {
                if (chart.canvas && window.Chart.getChart?.(chart.canvas) === chart) {
                    // 悬停提示仍可持有旧行；只停用故障实例的插件后，再释放该实例。
                    chart.options.plugins = false;
                    chart.update('none');
                    chart.destroy();
                }
            } catch {
                console.warn('社区图表释放失败');
            }
            // 首次销毁中断过的画布一律替换。
            return false;
        }
    }

    function clear() {
        for (const chart of charts.splice(0)) {
            const canvas = chart.canvas;
            // 单张图无法销毁时仍撤下旧像素，并继续释放另一张图。
            if (!destroy(chart) && canvas) resetCanvas(canvas);
        }
    }

    function drawChart(canvas, config) {
        if (window.Chart.getChart?.(canvas)) return;
        try {
            charts.push(new window.Chart(canvas.getContext('2d'), config));
        } catch {
            // Chart.js 可能已登记在初始化插件中断前创建的实例。
            const partial = window.Chart.getChart?.(canvas);
            if (partial) destroy(partial);
            resetCanvas(canvas);
            console.warn('社区图表绘制失败');
        }
    }

    function render(rankings, summary) {
        clear();
        if (!window.Chart) return;

        const riskCanvas = document.getElementById('riskLevelChart');
        const scatterCanvas = document.getElementById('vulnScatterChart');
        if (!riskCanvas || !scatterCanvas) {
            return;
        }

        const heatCounts = summary.heatrisk_counts || {};
        drawChart(riskCanvas, {
            type: 'bar',
            data: {
                labels: heatLevels.map(grade => String(grade.level)),
                datasets: [{
                    label: '社区数量',
                    data: heatLevels.map(grade => toNumber(heatCounts[grade.level], 0)),
                    backgroundColor: heatLevels.map(grade => grade.color),
                    borderColor: '#334155',
                    borderWidth: 1
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { display: false }
                },
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: { precision: 0 }
                    }
                }
            }
        });

        const scatterData = [];
        for (const row of rankings) {
            const x = indexValue(row.svi_percentile);
            const y = indexValue(row.risk_index);
            if (x === null || y === null) continue;
            scatterData.push({
                x, y, label: row.community || '--',
                r: Math.max(4, Math.min(16, Math.sqrt(Math.max(0, toNumber(row.population, 0)) / 120)))
            });
        }

        drawChart(scatterCanvas, {
            type: 'bubble',
            data: {
                datasets: [{
                    label: '社区',
                    data: scatterData,
                    backgroundColor: 'rgba(37, 99, 235, 0.45)',
                    borderColor: '#1d4ed8',
                    borderWidth: 1.1
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    x: {
                        min: 0,
                        max: 100,
                        title: {
                            display: true,
                            text: 'SVI-like 分位'
                        }
                    },
                    y: {
                        min: 0,
                        max: 100,
                        title: {
                            display: true,
                            text: '综合风险指数'
                        }
                    }
                },
                plugins: {
                    tooltip: {
                        callbacks: {
                            label(context) {
                                const raw = context.raw || {};
                                return `${raw.label || '--'}：SVI ${formatNumber(raw.x, 1)}%，风险 ${formatNumber(raw.y, 1)}`;
                            }
                        }
                    }
                }
            }
        });
    }

    return {render, clear};
};

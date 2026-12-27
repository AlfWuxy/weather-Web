'use strict';

const assert = require('node:assert/strict');
const { origin, visit } = require('./page.cjs');

const riskAPI = origin + '/api/community/risk-map-v2';

async function communityRisk(page) {
    // 先注册响应监听，避免本地接口在页面导航完成前返回。
    const [response] = await Promise.all([page.waitForResponse(riskAPI), visit(page, '/community-risk')]);
    assert.equal(response.status(), 503);
    const body = await response.json();
    assert.ok(body.success === false && body.error === 'weather_unavailable', '缺实况时地图必须关闭风险输出');
    await page.locator('#weatherUnavailableAlert').waitFor();
    assert.match(await page.locator('#community-list').innerText(), /天气更新后显示/);
}

async function alertTrend(page, path, width) {
    const canvas = page.locator('#trendChart');
    await canvas.waitFor({ state: 'visible' });
    const result = await canvas.evaluate(element => {
        const chart = window.Chart?.getChart('trendChart');
        if (!chart) return null;
        const rect = element.getBoundingClientRect();
        return {
            drawn: chart.ctx?.canvas === element && chart.chartArea?.width > 0 && chart.chartArea?.height > 0,
            left: rect.left, right: rect.right,
            start: document.querySelector('[name="start_date"]').valueAsNumber,
            end: document.querySelector('[name="end_date"]').valueAsNumber,
            dates: chart.data.labels,
            series: chart.data.datasets.map((dataset, index) => ({
                label: dataset.label, type: chart.getDatasetMeta(index).type,
                count: dataset.data.length, visible: chart.isDatasetVisible(index),
            })),
        };
    });
    assert.ok(result?.drawn, '趋势图没有可用的画布和绘图区');
    assert.ok(result.left >= -1 && result.right <= width + 1,
        '趋势图横向超出视口，画布边界 ' + result.left + '～' + result.right + 'px');
    // 用筛选表单的起止日核对每个日期，跨月和跨年均按 UTC 日历步进。
    const day = 86400000;
    assert.ok(result.dates.length > 0, '趋势图缺少日期');
    assert.equal(result.dates.length, (result.end - result.start) / day + 1, '日期数与筛选区间不符');
    const dates = result.dates.map((_, index) => new Date(result.start + index * day).toISOString().slice(5, 10));
    assert.deepEqual(result.dates, dates, '趋势图日期顺序错误');
    const labels = path === '/alerts/history'
        ? ['预警数', '命中预警', '实况超阈值事件']
        : ['可核验预警', '命中预警', '观测事件', '被覆盖事件'];
    assert.deepEqual(result.series, labels.map(label => ({
        label, type: 'line', count: dates.length, visible: true,
    })), '趋势图曲线名称、顺序、点数或可见性错误');
}

module.exports = { riskAPI, communityRisk, alertTrend };

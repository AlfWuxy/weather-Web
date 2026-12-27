'use strict';

const assert = require('node:assert/strict');
const { visit, layout, inside } = require('./page.cjs');
const { setLargeText } = require('./navigation.cjs');

function titleVisible() {
    for (let el = document.querySelector('main h1'); el; el = el.parentElement) {
        const css = getComputedStyle(el);
        if (css.opacity !== '1' || css.visibility !== 'visible') return false;
    }
    return true;
}

async function home(page, width, height) {
    const iconVisible = await page.locator('.ai-chat-toggle .bi-robot').evaluate(async el => {
        const icon = getComputedStyle(el, '::before');
        const faces = await document.fonts.load('20px "bootstrap-icons"');
        return faces.some(face => face.status === 'loaded') && icon.fontFamily.includes('bootstrap-icons') &&
            !['none', 'normal', '""'].includes(icon.content) && el.getBoundingClientRect().width > 0;
    });
    assert.ok(iconVisible, 'AI 入口未显示本地图标');
    const title = page.locator('main h1').first();
    const box = await title.boundingBox();
    assert.ok(inside(box, width, height), '首屏标题未完整落在视口内，边界 ' + JSON.stringify(box));
    assert.equal(await title.locator('.word').count(), 0, '标题文字被拆碎');
    const hero = page.locator('main .yl-lifestyle-media img');
    assert.ok(await hero.evaluate(img => img.complete && img.naturalWidth > 0 && img.alt.trim() &&
        img.loading !== 'lazy' && img.getAttribute('fetchpriority') === 'high'),
        '首页主图缺少可用的优先加载图片或替代文本');
    // 从普通过渡到减弱动效，离屏内容也必须可见。切换回去时首屏仍须可读。
    await page.waitForFunction(titleVisible);
    const selectors = '.yl-fade-up, .yl-section, .narrative-step, [data-animate-in]';
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.waitForFunction(selector => [...document.querySelectorAll(selector)].every(el => {
        const style = getComputedStyle(el);
        return style.opacity === '1' && style.transform === 'none';
    }), selectors);
    await page.emulateMedia({ reducedMotion: 'no-preference' });
    await page.waitForFunction(titleVisible);
}

async function metricTargets(page) {
    // 首屏遮罩在加载后才放行指针，放行前命中的是遮罩自身。
    await page.waitForFunction(() => {
        const loader = document.getElementById('pageLoader');
        return !loader || getComputedStyle(loader).pointerEvents === 'none';
    });
    const controls = await page.locator('main .yl-metric-info').all();
    assert.ok(controls.length, '老人页缺少指标解释控件');
    for (const control of controls) {
        const misses = await control.evaluate(el => {
            el.scrollIntoView({ block: 'center', behavior: 'instant' });
            const r = el.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            // 命中测试包含向外扩展的伪元素，同时排除被别的控件盖住的点击区。
            const dx = r.width >= 44 ? 21 : 21.9, dy = r.height >= 44 ? 21 : 21.9;
            const points = [[0, 0], [-dx, 0], [dx, 0], [0, -dy], [0, dy]];
            return points.map(([h, v]) => {
                const hit = document.elementFromPoint(x + h, y + v);
                return el.contains(hit) ? null : [h, v, hit?.tagName, hit?.className, r.width, r.height];
            }).filter(Boolean);
        });
        assert.deepEqual(misses, [], '老人页指标控件的实际点击区小于 44×44px 或被遮挡 ' + JSON.stringify(misses));
    }
}

async function largeText(page, path, width) {
    const copy = page.locator('main h1, main h2, main h3, main p');
    const sizes = () => copy.evaluateAll(items => items.map(el => parseFloat(getComputedStyle(el).fontSize)));
    const before = await sizes();
    assert.ok(before.length, '缺少字号检查样本');
    const bodySize = () => page.locator('body').evaluate(el => parseFloat(getComputedStyle(el).fontSize));
    const bodyBefore = await bodySize();
    if (path === '/elder-mode') await metricTargets(page);
    await setLargeText(page, width < 992, true);
    try {
        const after = await sizes();
        const bodyAfter = await bodySize();
        assert.ok(bodyAfter > bodyBefore, '大字模式下正文基准字号没有增大');
        assert.equal(after.length, before.length);
        after.forEach((size, index) => assert.ok(size >= before[index],
            '放大后第 ' + (index + 1) + ' 段从 ' + before[index] + 'px 缩小为 ' + size + 'px'));
        assert.ok(after.some((size, index) => size > before[index]), '标题和正文段落的实际字号均未增大');
        await layout(page, width);
        if (path === '/elder-mode') await metricTargets(page);
        return bodyBefore + '→' + bodyAfter + 'px';
    } finally {
        await setLargeText(page, width < 992, false);
    }
}

async function assessment(page) {
    const form = page.locator('#assessForm');
    const first = form.locator('[name="outdoor_exposure"][value="low"]');
    const progress = async count => {
        await page.waitForFunction(count => {
            const bar = document.getElementById('progressBar');
            if (!bar || bar.getAttribute('aria-valuenow') !== String(count)) return false;
            const track = bar.parentElement.getBoundingClientRect().width;
            return track > 0 && Math.abs(bar.getBoundingClientRect().width - track * count / 5) <= 1;
        }, count);
        assert.equal(await page.locator('#progressTxt').innerText(), count + ' / 5');
        assert.equal(await form.locator('.assess-opt:checked').count(), count);
    };
    await progress(0);
    const prior = form.locator('[data-metric-info="screening_score"]');
    await prior.focus();
    await page.keyboard.press('Tab');
    // macOS WebKit 按系统键盘偏好，可能仅在 Option+Tab 时遍历所有表单控件。
    if (!await first.evaluate(el => el.matches(':focus')) && process.platform === 'darwin' &&
        page.context().browser().browserType().name() === 'webkit') {
        await prior.focus();
        await page.keyboard.press('Alt+Tab');
    }
    assert.ok(await first.evaluate(el => el.matches(':focus-visible')), '键盘无法进入自评选项');
    assert.ok(await first.evaluate(el => {
        const ring = getComputedStyle(el.labels[0]);
        return ring.outlineStyle !== 'none' && parseFloat(ring.outlineWidth) > 0;
    }), '当前选项没有可见的焦点环');
    await page.keyboard.press('Space');
    assert.ok(await first.isChecked());
    await progress(1);
    await page.keyboard.press('ArrowRight');
    assert.ok(await form.locator('[name="outdoor_exposure"][value="medium"]').isChecked());
    await progress(1);
    await form.locator('label[for="assess-hydration-good"]').click();
    await progress(2);
    const answers = await form.evaluate(el => {
        const fields = new FormData(el);
        fields.delete('csrf_token');
        return Array.from(fields);
    });
    assert.deepEqual(answers, [['outdoor_exposure', 'medium'], ['hydration', 'good']]);

    // 浏览器可在历史导航时恢复选项而不触发 change。仅核对恢复后的实际选中情况。
    // 仅验证原生后退恢复，不启动另一业务页的图片与接口加载。
    await page.goto('about:blank');
    await page.goBack();
    await form.waitFor();
    await progress(await form.locator('.assess-opt:checked').count());
    await form.evaluate(el => el.reset());
    await progress(0);
    await form.evaluate(el => {
        window.dispatchEvent(new Event('pageshow'));
        el.querySelector('[name="symptom_level"]').checked = true;
    });
    await progress(1);
    await form.evaluate(el => el.reset());
    await progress(0);
}

async function missingForecast(page) {
    const panel = page.locator('.yl-panel-forecast');
    await panel.getByText('暂无实时 7 日预报', { exact: true }).waitFor();
    assert.equal(await panel.locator('.day').count(), 0, '普通首页误用了合成预报');
    assert.equal(await page.getByText(/^合成预警详情/).count(), 0, '普通首页误用了合成预警');
}

async function dashboardDetails(page, width) {
    const alerts = page.locator('.yl-panel-alerts');
    const days = page.locator('.yl-panel-forecast .day');
    assert.equal(await days.count(), 7, '合成预览需展示七张日卡');
    const day = days.first();
    const note = day.locator(':scope > :has([data-metric-info="forecast_visit_probability"])');
    assert.match(await note.innerText(), /高负荷[\s\S]*可预报性/);
    // 按实际文案和卡片结构定位，旧版模板上的固定字号也应能被检查发现。
    const samples = [
        ['预警说明', alerts.getByText(/^合成预警详情/)], ['预警日期和地点', alerts.locator('.meta')],
        ['逐日天气', day.getByText('合成预报样本', { exact: true })],
        ['高负荷与可预报性', note],
        ['星期', day.locator('.dow')], ['温度', day.locator('.t')], ['风险标签', day.locator('.rk')],
    ];
    const sizes = () => Promise.all(samples.map(async ([, element]) => {
        await element.waitFor({ state: 'visible' });
        return element.evaluate(el => parseFloat(getComputedStyle(el).fontSize));
    }));
    const before = await sizes();
    await setLargeText(page, width < 992, true);
    try {
        const after = await sizes();
        const unchanged = samples.flatMap(([name], i) =>
            after[i] > before[i] ? [] : [name + ' ' + before[i] + '→' + after[i] + 'px']);
        assert.deepEqual(unchanged, [], '普通用户首页的大字模式未放大以下内容');
        await layout(page, width);
    } finally {
        await setLargeText(page, width < 992, false);
    }
    await visit(page, '/dashboard');
    await missingForecast(page);
}

async function careFeedback(page) {
    const button = page.locator('.feedback-btn').first();
    const receipt = await button.getAttribute('aria-describedby');
    assert.ok(receipt, '照护反馈没有回执提示');
    await button.click();
    await page.waitForFunction(id => document.getElementById(id)?.textContent === '已提交', receipt);
    assert.equal(await button.getAttribute('aria-disabled'), 'true');
}

module.exports = { home, largeText, assessment, missingForecast, dashboardDetails, careFeedback };

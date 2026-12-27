'use strict';

// 请从 ui_smoke_server.py 运行，以便真实登录只接触本轮合成账号和临时库。
const assert = require('node:assert/strict');
const playwright = require('playwright');
const origin = process.argv[2];
assert.match(origin || '', /^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/);
assert.ok(process.env.UI_QA_PASSWORD, '缺少本轮合成账号密码');
const engines = (process.env.UI_QA_ENGINES || 'chromium,firefox,webkit').split(',').map(name => name.trim());
assert.ok(engines.every(name => ['chromium', 'firefox', 'webkit'].includes(name)), '不支持的浏览器');

const screens = [
    [320, 568], [390, 844], [844, 390], [768, 1024], [1024, 768], [1024, 320], [1440, 900],
];
const publicPages = ['/', '/entry', '/login', '/register', '/risk', '/cooling', '/transparency',
    '/about/trust-network', '/action', '/elder'];
const dashboardSample = '/dashboard?ui_qa_forecast=1';
// 首项是各角色走真实登录表单后的默认落点，后续项覆盖不同类型的正文和控件。
const rolePages = {
    user: ['/dashboard', dashboardSample, '/', '/elder-mode', '/health-assessment', '/family-members', '/profile', '/pairs', '/ai-qa'],
    caregiver: ['/caregiver', '/caregiver/pair/1'],
    community: ['/community', '/community-risk'],
    admin: ['/admin', '/admin/users', '/alerts/history', '/alerts/accuracy'],
};
const bodyScales = new Set();
const riskAPI = origin + '/api/community/risk-map-v2';
let checks = 0;
let failures = 0;

async function isolatedContext(browser, options, problems) {
    const context = await browser.newContext({ ...options, serviceWorkers: 'block' });
    await context.route('**/*', route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin === origin) return route.continue();
        problems.push('外站请求 ' + url.origin + url.pathname);
        return route.abort('blockedbyclient');
    });
    await context.routeWebSocket('**/*', socket => {
        problems.push('意外 WebSocket ' + new URL(socket.url()).origin);
        return socket.close();
    });
    return context;
}

async function visit(page, path) {
    const [offlineRisk, response] = await Promise.all([
        path === '/community-risk' ? page.waitForResponse(riskAPI) : null,
        page.goto(origin + path),
    ]);
    assert.equal(response?.status(), 200, path + ' 的 HTTP 状态');
    assert.equal(page.url(), origin + path, '页面发生意外跳转');
    if (offlineRisk) {
        assert.equal(offlineRisk.status(), 503);
        const body = await offlineRisk.json();
        assert.ok(body.success === false && body.error === 'weather_unavailable', '缺实况时地图必须关闭风险输出');
        await page.locator('#weatherUnavailableAlert').waitFor();
        assert.match(await page.locator('#community-list').innerText(), /天气更新后显示/);
    }
}

async function layout(page, width) {
    // 先让懒加载图片开始加载，再核验浏览器实际选到的图像是否可解码。
    await page.locator('img[loading="lazy"]').evaluateAll(images => images.forEach(img => { img.loading = 'eager'; }));
    await page.waitForFunction(() => [...document.images].every(img => img.complete));
    const result = await page.evaluate(async () => {
        await document.fonts.ready;
        const root = document.documentElement;
        return {
            title: document.title.trim(),
            body: document.querySelector('main')?.innerText.trim().length || 0,
            width: root.scrollWidth,
            broken: [...document.images].filter(img => !img.naturalWidth).map(img => img.currentSrc || img.src),
        };
    });
    assert.ok(result.title && result.body > 15, '缺少页面标题或正文');
    assert.ok(result.width <= width + 1, '页面横滚 ' + result.width + 'px，视口 ' + width + 'px');
    assert.deepEqual(result.broken, [], '图片加载失败');
}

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

async function setLargeText(page, narrow, enabled) {
    const input = page.locator((narrow ? '#elderModeToggle' : '#elderModeDesktop') + '[data-elder-mode]');
    assert.equal(await input.count(), 1, '当前视口的大字开关缺失');
    const drawer = page.locator('#appNavDrawer');
    const menu = page.locator('#appMegaMenu');
    if (narrow) {
        await page.locator('button[aria-controls="appNavDrawer"]').click();
        await page.locator('#appNavDrawer.show').waitFor();
    } else {
        const trigger = page.locator('[data-nav-more-trigger="desktop"]');
        await trigger.focus();
        if (await trigger.getAttribute('aria-expanded') !== 'true') await trigger.press('Enter');
        await page.locator('#appMegaMenu[aria-hidden="false"]').waitFor();
    }
    await input.setChecked(enabled);
    await page.waitForFunction(on => document.body.classList.contains('elder-mode') === on, enabled);
    if (narrow) {
        await drawer.getByRole('button', { name: '关闭', exact: true }).click();
        await drawer.waitFor({ state: 'hidden' });
    } else {
        await input.press('Escape');
        await menu.waitFor({ state: 'hidden' });
    }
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
        bodyScales.add(bodyBefore + '→' + bodyAfter + 'px');
        assert.equal(after.length, before.length);
        after.forEach((size, index) => assert.ok(size >= before[index],
            '放大后第 ' + (index + 1) + ' 段从 ' + before[index] + 'px 缩小为 ' + size + 'px'));
        assert.ok(after.some((size, index) => size > before[index]), '标题和正文段落的实际字号均未增大');
        await layout(page, width);
        if (path === '/elder-mode') await metricTargets(page);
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

async function login(page, role) {
    await page.context().clearCookies();
    await visit(page, '/login');
    const form = page.locator('form[action="/login"]');
    await form.locator('[name="username"]').fill('qa_' + role);
    await form.locator('[name="password"]').fill(process.env.UI_QA_PASSWORD);
    await form.locator('button[type="submit"]').click();
    await page.waitForURL(origin + rolePages[role][0]);
    assert.ok((await page.locator('#appNavDrawer').textContent()).includes('qa_' + role), '登录后未显示对应合成账号');
}

function inside(box, width, height) {
    return box && box.width > 0 && box.height > 0 && box.x >= -1 && box.y >= -1 &&
        box.x + box.width <= width + 1 && box.y + box.height <= height + 1;
}

function lastControl(container) {
    return container.locator('a[href]:visible, button:enabled:visible, input:enabled:visible, select:enabled:visible').last();
}

async function mobileMenu(page, width, height) {
    const toggle = page.locator('button[aria-controls="appNavDrawer"]');
    const button = await toggle.boundingBox();
    assert.ok(inside(button, width, height) && button.width >= 44 && button.height >= 44, '抽屉按钮的触控区不足或超出视口');
    const drawer = page.locator('#appNavDrawer');
    await toggle.click();
    await page.locator('#appNavDrawer.show').waitFor();
    const label = drawer.locator('label[for="elderModeToggle"]');
    await label.scrollIntoViewIfNeeded();
    // 等待滚动后的合成帧，仍然要求整块标签可点，避免把上一帧的命中结果当成遮挡。
    await page.waitForFunction(() => {
        const target = document.querySelector('#appNavDrawer label[for="elderModeToggle"]');
        const r = target.getBoundingClientRect();
        return r.height >= 44 && r.width >= 44 && [[0, 0], [0, -21], [0, 21], [-21, 0], [21, 0]].every(
            ([dx, dy]) => target.contains(document.elementFromPoint(r.left + r.width / 2 + dx, r.top + r.height / 2 + dy)));
    });
    await label.click({ trial: true });
    const scroll = drawer.locator('.offcanvas-body');
    const last = lastControl(scroll);
    await last.scrollIntoViewIfNeeded();
    assert.ok(inside(await last.boundingBox(), width, height), '抽屉末项不可见');
    assert.ok(await scroll.evaluate(el => el.scrollHeight <= el.clientHeight + 1 || el.scrollTop > 0), '抽屉内容未独立滚动');
    await drawer.getByRole('button', { name: '关闭', exact: true }).click();
    await drawer.waitFor({ state: 'hidden' });
    await page.locator('.offcanvas-backdrop').waitFor({ state: 'detached' });
    assert.ok(await toggle.evaluate(el => document.activeElement === el), '关闭抽屉后焦点未恢复');
    const scrollRestored = await page.evaluate(() => {
        if (getComputedStyle(document.body).overflowY === 'hidden') return false;
        const root = document.scrollingElement;
        window.scrollTo({ top: 200, behavior: 'instant' });
        const reachable = root.scrollHeight <= root.clientHeight + 1 || root.scrollTop > 0;
        window.scrollTo({ top: 0, behavior: 'instant' });
        return reachable;
    });
    assert.ok(scrollRestored, '关闭抽屉后正文不能滚动');
    await toggle.click();
    await drawer.locator('a[href="/cooling"]').click();
}

async function desktopMenu(page, width, height) {
    const trigger = page.locator('[data-nav-more-trigger="desktop"]');
    const panel = page.locator('#appMegaMenu');
    await trigger.focus();
    await trigger.press('Enter');
    await page.locator('#appMoreMenu.is-open').waitFor();
    assert.ok(inside(await panel.boundingBox(), width, height), '桌面菜单超出视口');
    const last = lastControl(panel);
    await last.scrollIntoViewIfNeeded();
    assert.ok(inside(await last.boundingBox(), width, height), '桌面菜单末项不可见');
    await last.focus();
    await last.press('Escape');
    assert.equal(await trigger.getAttribute('aria-expanded'), 'false', 'Esc 未关闭桌面菜单');
    assert.ok(await trigger.evaluate(el => document.activeElement === el), 'Esc 后焦点未回到更多按钮');
    await trigger.press('Enter');
    await last.focus();
    await last.press('Tab');
    await page.locator('#appMegaMenu[aria-hidden="true"]').waitFor({ state: 'attached' });
    await trigger.focus();
    await trigger.press('Enter');
    await panel.locator('a[href="/cooling"]').click();
}

async function desktopNavigationDetails(page) {
    await page.clock.install();
    await visit(page, '/profile');
    const root = page.locator('#appMoreMenu');
    const trigger = page.locator('[data-nav-more-trigger="desktop"]');
    const first = page.locator('#appMegaMenu a').first();
    const away = page.locator('.navbar-brand');
    const field = page.locator('#email');
    const state = open => page.waitForFunction(open => {
        const menu = document.getElementById('appMoreMenu');
        return menu.classList.contains('is-open') === open &&
            menu.querySelector('button').getAttribute('aria-expanded') === String(open) &&
            document.getElementById('appMegaMenu').getAttribute('aria-hidden') === String(!open);
    }, open);
    await field.focus();
    assert.equal(await pressEscape(page), false);
    await waitForFocus(page, '#email');
    await away.hover();
    await trigger.hover();
    await state(true);
    // 同一轮事件内离开再进入，推进浏览器时钟，能观测旧关闭定时器是否真的被撤销。
    await root.evaluate(el => {
        el.dispatchEvent(new MouseEvent('mouseleave'));
        el.dispatchEvent(new MouseEvent('mouseenter'));
    });
    await page.clock.fastForward(500);
    await state(true);
    await away.hover();
    await page.clock.fastForward(500);
    await state(false);

    await trigger.click();
    await away.hover();
    await page.clock.fastForward(500);
    await root.dispatchEvent('pointerdown');
    await state(true);
    await page.mouse.click(1, 1);
    await state(false);
    await trigger.click();
    await state(true);
    await trigger.click();
    await state(false);

    await field.focus();
    await away.hover();
    await trigger.hover();
    assert.equal(await pressEscape(page), false);
    await state(false);
    await waitForFocus(page, '#email');
    await away.hover();
    await trigger.hover();
    await first.focus();
    await away.hover();
    await page.clock.fastForward(500);
    await state(true);
    assert.equal(await pressEscape(page), true);
    await waitForFocus(page, '[data-nav-more-trigger="desktop"]');

    await trigger.press('Enter');
    await first.focus();
    // 平台的 Tab 顺序不同，单独验证补查时焦点仍在真实链接上的分支。
    await first.dispatchEvent('keydown', { key: 'Tab' });
    await page.clock.fastForward(1);
    await state(true);
    await first.evaluate(el => el.blur());
    await page.clock.fastForward(500);
    await state(true);
    await first.focus();
    await field.focus();
    await state(false);
    await trigger.press('Enter');
    // 模拟浏览器未给出新焦点：原生 blur 只产生 relatedTarget 为空的 focusout。
    await first.evaluate(el => el.addEventListener('keydown', event => {
        if (event.key === 'Tab') { event.preventDefault(); el.blur(); }
    }, { once: true }));
    await first.press('Tab');
    await page.clock.fastForward(1);
    await state(false);

    const size = page.viewportSize();
    await trigger.press('Enter');
    for (const height of [size.height, 380]) {
        await page.setViewportSize({ width: size.width, height });
        await page.waitForFunction(() => {
            const room = innerHeight - document.querySelector('.navbar').getBoundingClientRect().bottom - 24;
            return Math.abs(parseFloat(document.getElementById('appMegaMenu').style.getPropertyValue('--app-menu-room')) - room) < 1;
        });
    }
    await page.setViewportSize({ width: 390, height: 844 });
    await state(false);
    await page.setViewportSize(size);
    await trigger.press('Enter');
    await state(true);
    await trigger.press('Escape');
}

async function navigationPreferences(page) {
    const size = page.viewportSize();
    const synced = enabled => page.waitForFunction(enabled => {
        const toggles = [...document.querySelectorAll('[data-elder-mode]')];
        return toggles.length === 2 && toggles.every(input => input.checked === enabled) &&
            document.body.classList.contains('elder-mode') === enabled;
    }, enabled);
    await setLargeText(page, false, true);
    await page.reload();
    await synced(true);
    assert.equal(await page.evaluate(() => localStorage.getItem('elderMode')), '1');
    await page.setViewportSize({ width: 390, height: 844 });
    await setLargeText(page, true, false);
    await synced(false);
    assert.equal(await page.evaluate(() => localStorage.getItem('elderMode')), null);
    await page.setViewportSize(size);
    await setLargeText(page, false, true);
    // 只在设置页拒绝该偏好的读写；随后匿名页面仍应恢复此前真实保存的值。
    await page.addInitScript(() => {
        if (location.pathname !== '/profile') return;
        for (const method of ['getItem', 'setItem', 'removeItem']) {
            const original = Storage.prototype[method];
            Storage.prototype[method] = function (key, ...args) {
                if (key === 'elderMode') throw new DOMException('存储已禁用', 'SecurityError');
                return original.call(this, key, ...args);
            };
        }
    });
    await page.reload();
    await synced(false);
    await page.setViewportSize({ width: 390, height: 844 });
    await setLargeText(page, true, true);
    await synced(true);
    await page.setViewportSize(size);
    await setLargeText(page, false, false);
    await synced(false);
    await page.context().clearCookies();
    await visit(page, '/login');
    assert.equal(await page.locator('[data-elder-mode]').count(), 0);
    assert.ok(await page.locator('body.elder-mode').count(), '未登录时应恢复保存的大字设置');
    await anonymousChat(page);
}

async function waitForFocus(page, selector) {
    await page.waitForFunction(selector => document.activeElement?.matches(selector), selector);
}

async function pressEscape(page) {
    await page.evaluate(() => document.addEventListener('keydown', event => {
        window.qaEscapeHandled = event.defaultPrevented;
    }, { once: true }));
    await page.keyboard.press('Escape');
    return page.evaluate(() => window.qaEscapeHandled);
}

async function questionDialog(page, width) {
    const opener = page.locator('#openAiChat');
    const toggle = page.locator('.ai-chat-toggle');
    const close = page.locator('.ai-chat-close');
    const input = page.locator('#ai-chat-input');
    const dialog = page.locator('#ai-chat-window');
    // 在同一文档加载真正的脚本两次，记录真实点击冒泡和每一次持久化开关。
    await page.evaluate(() => {
        window.qaChatWrites = [];
        window.qaChatClicks = 0;
        document.addEventListener('click', () => window.qaChatClicks++);
        const save = Storage.prototype.setItem;
        Storage.prototype.setItem = function (key, value) {
            if (key === 'ai_chat_open') window.qaChatWrites.push(value);
            return save.call(this, key, value);
        };
    });
    const script = page.locator('script[src*="/js/ai-floating-chat.js"]');
    assert.equal(await script.count(), 1, '共用浮窗脚本应由模板加载一次');
    await page.addScriptTag({ url: await script.getAttribute('src') });
    await toggle.click();
    await waitForFocus(page, '#ai-chat-input');
    await close.click();
    await waitForFocus(page, '.ai-chat-toggle');
    await opener.locator('i').click();
    await waitForFocus(page, '#ai-chat-input');
    assert.equal(await dialog.getAttribute('aria-hidden'), 'false');
    assert.equal(await toggle.getAttribute('aria-expanded'), 'true');
    assert.equal(await pressEscape(page), true);
    await waitForFocus(page, '#openAiChat');
    const clicks = await page.evaluate(() => window.qaChatClicks);
    await opener.press('Enter');
    await waitForFocus(page, '#ai-chat-input');
    await input.click();
    assert.equal(await dialog.getAttribute('aria-hidden'), 'false');
    if (width < 768) {
        // 手机浮窗占满屏幕，用底层页面发出的冒泡点击验证外部事件不会关闭它。
        await page.locator('main').dispatchEvent('click');
        assert.equal(await dialog.getAttribute('aria-hidden'), 'false');
        assert.equal(await page.evaluate(() => window.qaChatClicks), clicks + 3);
        await close.click();
        await waitForFocus(page, '#openAiChat');
    } else {
        const outside = page.locator('[data-nav-more-trigger="desktop"]');
        await outside.focus();
        await outside.press('Enter');
        await waitForFocus(page, '[data-nav-more-trigger="desktop"]');
        assert.equal(await page.evaluate(() => window.qaChatClicks), clicks + 3);
    }
    assert.equal(await dialog.getAttribute('aria-hidden'), 'true');
    assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
    assert.deepEqual(await page.evaluate(() => window.qaChatWrites), ['1', '0', '1', '0', '1', '0']);
}

async function anonymousChat(page) {
    assert.ok(await page.locator('#ai-chat-input').isDisabled());
    await page.locator('.ai-chat-toggle').click();
    await waitForFocus(page, '.ai-chat-close');
    await page.locator('.ai-chat-close').click();
    await waitForFocus(page, '.ai-chat-toggle');
    const user = 'form[action="/login"] input[name="username"]';
    await page.locator(user).focus();
    await page.evaluate(() => window.AIChat.open());
    await waitForFocus(page, '.ai-chat-close');
    await page.locator(user).click();
    await waitForFocus(page, user);
    assert.equal(await page.locator('#ai-chat-window').getAttribute('aria-hidden'), 'true');
    await page.evaluate(() => window.AIChat.open());
    assert.equal(await page.evaluate(() => localStorage.getItem('ai_chat_open')), '1');
    await page.evaluate(() => window.AIChat.close());
    await waitForFocus(page, user);
    assert.equal(await page.evaluate(() => localStorage.getItem('ai_chat_open')), '0');
}

async function chatPosition(page) {
    const size = page.viewportSize();
    const toggle = page.locator('.ai-chat-toggle');
    const close = page.locator('.ai-chat-close');
    const position = () => page.evaluate(() => JSON.parse(localStorage.getItem('ai_chat_position')));
    const inView = () => page.waitForFunction(() =>
        ['#ai-chat-window', '.ai-chat-close', '#ai-chat-send'].every(selector => {
            const rect = document.querySelector(selector).getBoundingClientRect();
            return rect.width > 0 && rect.height > 0 && rect.left >= -1 && rect.top >= -1 &&
                rect.right <= innerWidth + 1 && rect.bottom <= innerHeight + 1;
        }));
    await page.evaluate(() => localStorage.removeItem('ai_chat_position'));
    await page.reload();
    await toggle.click();
    await close.click();
    await visit(page, '/profile');
    const initial = await toggle.boundingBox();
    const x = initial.x + initial.width / 2, y = initial.y + initial.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 2, y + 1);
    await page.mouse.up();
    assert.equal(await position(), null, '普通点击跨页时不应留下拖动坐标');
    await inView();
    await close.click();

    // 旧版本会保存右下角收起时的坐标，展开后关闭和发送按钮都应留在屏内。
    await page.evaluate(() => localStorage.setItem('ai_chat_position',
        JSON.stringify({ left: innerWidth - 50, top: innerHeight - 50 })));
    await page.reload();
    await toggle.click();
    await inView();
    await close.click();
    const old = await position();
    const box = await toggle.boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.move(size.width - 170, size.height - 140, { steps: 4 });
    await page.mouse.up();
    const dragged = await position();
    assert.ok(dragged.left < old.left && dragged.top < old.top, '实际拖动应记住新的位置');
    assert.equal(await toggle.getAttribute('aria-expanded'), 'false', '拖动松手应保持收起');
    await page.reload();
    const root = page.locator('#ai-floating-chat');
    const restored = await root.boundingBox();
    assert.ok(Math.abs(restored.x - dragged.left) <= 1 && Math.abs(restored.y - dragged.top) <= 1);
    await toggle.click();
    await inView();
    for (const viewport of [{ width: 1024, height: 320 }, { width: 390, height: 844 }, size]) {
        await page.setViewportSize(viewport);
        await inView();
        if (viewport.width === 390) {
            const dialog = await page.locator('#ai-chat-window').boundingBox();
            assert.equal(dialog.width, 390, '进入手机宽度后应让出桌面拖动位置');
        }
    }
    assert.deepEqual(await position(), dragged, '临时缩小窗口应保留拖动偏好');
    await close.click();
    assert.deepEqual(await root.boundingBox(), restored, '恢复桌面尺寸后应能回到原拖动位置');
}

async function chatEdgeGesture(page) {
    const mobile = page.viewportSize();
    const desktop = { width: 1440, height: 900 };
    const toggle = page.locator('.ai-chat-toggle');
    const root = page.locator('#ai-floating-chat');
    for (const y of [desktop.height - 1, 0]) {
        await page.setViewportSize(desktop);
        const box = await toggle.boundingBox();
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await page.mouse.down();
        await page.mouse.move(desktop.width - 1, y, { steps: 4 });
        await page.mouse.up();
        assert.equal(await toggle.getAttribute('aria-expanded'), 'false', '在边角松开拖动应保持收起');
        const end = await root.boundingBox();
        assert.ok(Math.abs(end.x + end.width - desktop.width) <= 1 &&
            (y === 0 ? Math.abs(end.y) : Math.abs(end.y + end.height - desktop.height)) <= 1, '应确实拖到视口边角');
        // 同一文档从鼠标切换到真实触屏，刚才在圆形按钮外松手不能吞掉这次点按。
        await page.setViewportSize(mobile);
        await toggle.tap();
        assert.equal(await toggle.getAttribute('aria-expanded'), 'true', '贴边拖动后的首次手机点按应打开浮窗');
        await page.locator('.ai-chat-close').tap();
    }
}

async function footerAccess(page, narrow, touch) {
    const original = await page.locator('body').evaluate(body => body.classList.contains('elder-mode'));
    try {
        for (const large of [false, true]) {
            // 连续跨页时等待本地资源收完，避免 Firefox 因离开上一页而取消仍在下载的站标。
            await page.waitForLoadState('networkidle');
            await visit(page, '/elder-mode');
            await setLargeText(page, narrow, large);
            await page.waitForLoadState('networkidle');
            const state = await page.locator('.site-footer').evaluate(async footer => {
                await document.fonts.ready;
                const root = document.scrollingElement;
                window.scrollTo({ top: root.scrollHeight, behavior: 'instant' });
                await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                const chat = document.getElementById('ai-floating-chat').getBoundingClientRect();
                const clear = r => r.width > 0 && r.height > 0 && r.left >= -1 && r.right <= innerWidth + 1 &&
                    r.top >= -1 && r.bottom <= innerHeight + 1 &&
                    (r.right <= chat.left || r.left >= chat.right || r.bottom <= chat.top || r.top >= chat.bottom);
                const missed = [...footer.querySelectorAll('nav a')].filter(link => {
                    const r = link.getBoundingClientRect();
                    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                    return !clear(r) || !link.contains(hit);
                }).map(link => link.textContent.trim());
                // 版权段落的盒子可能占满整行，检查字形所在的各行，避免把两侧留白算作遮挡。
                const range = document.createRange();
                range.selectNodeContents(footer.querySelector('p'));
                const lines = [...range.getClientRects()].filter(r => r.width && r.height);
                const privacy = footer.querySelector('nav a[href$="#privacy"]').getBoundingClientRect();
                return {
                    atBottom: root.scrollHeight - root.clientHeight - root.scrollTop <= 1,
                    missed, readable: lines.length > 0 && lines.every(clear),
                    x: privacy.left + privacy.width / 2, y: privacy.top + privacy.height / 2
                };
            });
            const mode = large ? '大字' : '普通字号';
            assert.ok(state.atBottom, mode + '未滚到页底');
            assert.deepEqual(state.missed, [], mode + '的页脚链接被遮挡');
            assert.ok(state.readable, mode + '的页脚版权文字被遮挡');
            // 直接点按实测坐标，防止自动滚动或改选点击位置掩盖浮钮拦截。
            if (touch) await page.touchscreen.tap(state.x, state.y);
            else await page.mouse.click(state.x, state.y);
            await page.waitForURL(origin + '/transparency#privacy');
        }
    } finally {
        await setLargeText(page, narrow, original);
    }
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

async function careFeedback(page) {
    const button = page.locator('.feedback-btn').first();
    const receipt = await button.getAttribute('aria-describedby');
    assert.ok(receipt, '照护反馈没有回执提示');
    await button.click();
    await page.waitForFunction(id => document.getElementById(id)?.textContent === '已提交', receipt);
    assert.equal(await button.getAttribute('aria-disabled'), 'true');
}

async function inspect(browser, engine, width, height) {
    const problems = [];
    const touch = width < 992 || (width === 1024 && height === 768);
    const context = await isolatedContext(browser, {
        viewport: { width, height }, hasTouch: touch,
        ...(engine === 'firefox' ? {} : { isMobile: touch }), reducedMotion: 'no-preference',
    }, problems);
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    page.setDefaultNavigationTimeout(12000);
    page.on('pageerror', error => problems.push(error.message));
    page.on('console', message => {
        if (message.type() !== 'error') return;
        // 无实况时，此 JSON 接口的状态、错误码和可见提示在 visit 中逐项核验。
        if (page.url() === origin + '/community-risk' && message.location().url === riskAPI) return;
        problems.push(message.text());
    });
    page.on('response', res => {
        if (res.url() === riskAPI && res.status() === 503 && page.url() === origin + '/community-risk') return;
        if (res.status() >= 400) problems.push(res.status() + ' ' + new URL(res.url()).pathname);
    });
    page.on('requestfailed', request => {
        const url = new URL(request.url());
        const error = request.failure()?.errorText || '资源加载失败';
        if (url.origin === origin) problems.push(error + ' ' + url.pathname);
    });
    async function check(label, action) {
        checks++;
        try {
            await action();
            assert.deepEqual(problems, [], '浏览器或资源错误');
            return true;
        } catch (error) {
            failures++;
            console.error(engine + ' ' + width + '×' + height + ' ' + label + ' [' + new URL(page.url()).pathname + '] ' +
                error.message + (problems.length ? '\n' + problems.join('\n') : ''));
            return false;
        } finally {
            problems.length = 0;
        }
    }
    try {
        const full = [320, 390, 1440].includes(width);
        for (const path of full ? publicPages : ['/']) {
            await check(path, async () => {
                await visit(page, path);
                if (path === '/') await home(page, width, height);
                await layout(page, width);
                if (path === '/' && width === 1440) {
                    await page.locator('html').evaluate(el => { el.style.fontSize = '200%'; });
                    await layout(page, width);
                }
            });
        }
        await page.emulateMedia({ reducedMotion: 'reduce' });
        for (const role of full ? Object.keys(rolePages) : ['admin']) {
            const ok = await check('登录 ' + role, () => login(page, role));
            if (!ok) continue;
            const landing = rolePages[role][0];
            for (const path of full ? rolePages[role] : [landing]) {
                await check(role + ' ' + path, async () => {
                    if (path !== landing) await visit(page, path);
                    if (path === '/alerts/history' || path === '/alerts/accuracy') await alertTrend(page, path, width);
                    await layout(page, width);
                    if (role === 'user' && path === '/dashboard') await missingForecast(page);
                    if (path === '/health-assessment') await assessment(page);
                    if (path === dashboardSample) await dashboardDetails(page, width);
                    if (path === '/ai-qa') await questionDialog(page, width);
                    if (path === '/ai-qa' && width === 1440) await chatPosition(page);
                    if (path === '/ai-qa' && width === 390) await chatEdgeGesture(page);
                    if (path === '/caregiver') await careFeedback(page);
                    if (role === 'user' && ['/', '/elder-mode'].includes(path)) await largeText(page, path, width);
                });
            }
            if (role === 'admin') await check('导航 → /cooling', async () => {
                if (width < 992) await mobileMenu(page, width, height);
                else await desktopMenu(page, width, height);
                await page.waitForURL(origin + '/cooling');
                await layout(page, width);
                await footerAccess(page, width < 992, touch);
            });
        }
        if (width === 1440) await check('桌面悬停、焦点、字号存储与匿名问答', async () => {
            await desktopNavigationDetails(page);
            await navigationPreferences(page);
        });
    } finally {
        await context.close();
    }
}

async function main() {
    for (const engine of engines) {
        // 拦截页面请求之外，浏览器后台流量也只能连接本机。只绕过测试站点所在的回环地址。
        const options = { headless: true, proxy: { server: 'http://127.0.0.1:1', bypass: '127.0.0.1' } };
        const browser = await playwright[engine].launch(options);
        try {
            for (const [width, height] of screens) await inspect(browser, engine, width, height);
            console.log(engine + ' 完成 ' + screens.length + ' 种视口检查');
        } finally {
            await browser.close();
        }
    }
    if (bodyScales.size) console.log('实测大字模式正文基准字号 ' + [...bodyScales].join('、'));
    console.log('界面检查通过 ' + (checks - failures) + '/' + checks);
    if (failures) process.exitCode = 1;
}

main().catch(error => { console.error(error); process.exitCode = 1; });

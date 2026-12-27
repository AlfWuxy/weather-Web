'use strict';

// 请从 ui_smoke_server.py 运行，以便真实登录只接触本轮合成账号和临时库。
const assert = require('node:assert/strict');
const playwright = require('playwright');
const { origin, visit, layout } = require('./ui/page.cjs');
const {
    mobileMenu, desktopMenu, desktopNavigationDetails, navigationPreferences, footerAccess,
} = require('./ui/navigation.cjs');
const { questionDialog, anonymousChat, chatPosition, chatEdgeGesture } = require('./ui/chat.cjs');
const {
    home, largeText, assessment, missingForecast, dashboardDetails, careFeedback,
} = require('./ui/health-pages.cjs');
const { riskAPI, communityRisk, alertTrend } = require('./ui/risk-pages.cjs');
const { legacyHeatExposure, heatRiskWorkbench, consumeGisRejection } = require('./ui/heat-exposure-gis.cjs');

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

async function waitForImages(pending, timeout) {
    const deadline = performance.now() + timeout;
    while (pending.size) {
        if (performance.now() >= deadline) {
            const paths = [...pending].map(request => new URL(request.url()).pathname);
            throw new Error('图片加载超时 ' + paths.join('、'));
        }
        // 等待期间的新请求也计入同一个截止时间。
        await new Promise(resolve => setTimeout(resolve, 15));
    }
}

async function inspect(browser, engine, width, height) {
    const problems = [];
    const touch = width < 992 || (width === 1024 && height === 768);
    const context = await isolatedContext(browser, {
        viewport: { width, height }, hasTouch: touch,
        ...(engine === 'firefox' ? {} : { isMobile: touch }), reducedMotion: 'no-preference',
    }, problems);
    const page = await context.newPage();
    const timeout = 5000;
    page.setDefaultTimeout(timeout);
    page.setDefaultNavigationTimeout(12000);
    page.on('pageerror', error => problems.push(error.message));
    page.on('console', message => {
        if (message.type() !== 'error') return;
        // 无实况时，此 JSON 接口的状态、错误码和可见提示在 communityRisk 中逐项核验。
        if (page.url() === origin + '/community-risk' && message.location().url === riskAPI) return;
        if (consumeGisRejection(page, message)) return;
        problems.push(message.text());
    });
    page.on('response', res => {
        if (res.url() === riskAPI && res.status() === 503 && page.url() === origin + '/community-risk') return;
        if (res.status() >= 400) problems.push(res.status() + ' ' + new URL(res.url()).pathname);
    });
    // 浏览器可能在 window.load 后继续取站点图标，document.images 不包含这些请求。
    const pendingImages = new Set();
    page.on('request', request => {
        if (request.resourceType() === 'image') pendingImages.add(request);
    });
    page.on('requestfinished', request => pendingImages.delete(request));
    page.on('requestfailed', request => {
        pendingImages.delete(request);
        const url = new URL(request.url());
        const error = request.failure()?.errorText || '资源加载失败';
        if (url.origin === origin) problems.push(error + ' ' + url.pathname);
    });
    async function check(label, action) {
        checks++;
        try {
            await action();
            await waitForImages(pendingImages, timeout);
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
                    if (path === '/community-risk') await communityRisk(page);
                    else if (path !== landing) await visit(page, path);
                    if (path === '/alerts/history' || path === '/alerts/accuracy') await alertTrend(page, path, width);
                    await layout(page, width);
                    if (role === 'user' && path === '/dashboard') await missingForecast(page);
                    if (path === '/health-assessment') await assessment(page);
                    if (path === dashboardSample) await dashboardDetails(page, width);
                    if (path === '/ai-qa') await questionDialog(page, width);
                    if (path === '/ai-qa' && width === 1440) await chatPosition(page);
                    if (path === '/ai-qa' && width === 390) await chatEdgeGesture(page);
                    if (path === '/caregiver') await careFeedback(page);
                    if (role === 'user' && ['/', '/elder-mode'].includes(path)) bodyScales.add(await largeText(page, path, width));
                });
            }
            if (role === 'user' && width === 1440) {
                await check('旧版热暴露 GIS', () => legacyHeatExposure(page));
                await check('热风险工作台矩阵与离线状态', () => heatRiskWorkbench(page));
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
            await anonymousChat(page);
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

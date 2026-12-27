'use strict';

const assert = require('node:assert/strict');
const { origin, visit, inside, waitForFocus, pressEscape } = require('./page.cjs');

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

module.exports = { setLargeText, mobileMenu, desktopMenu, desktopNavigationDetails, navigationPreferences, footerAccess };

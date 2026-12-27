'use strict';

const assert = require('node:assert/strict');
const { visit, waitForFocus, pressEscape } = require('./page.cjs');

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

module.exports = { questionDialog, anonymousChat, chatPosition, chatEdgeGesture };

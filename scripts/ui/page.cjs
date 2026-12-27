'use strict';

const assert = require('node:assert/strict');

const origin = process.argv[2];
assert.match(origin || '', /^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/);

async function visit(page, path) {
    const response = await page.goto(origin + path);
    assert.equal(response?.status(), 200, path + ' 的 HTTP 状态');
    assert.equal(page.url(), origin + path, '页面发生意外跳转');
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

function inside(box, width, height) {
    return box && box.width > 0 && box.height > 0 && box.x >= -1 && box.y >= -1 &&
        box.x + box.width <= width + 1 && box.y + box.height <= height + 1;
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

module.exports = { origin, visit, layout, inside, waitForFocus, pressEscape };

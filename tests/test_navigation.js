const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = readFileSync(path.join(__dirname, '../static/js/navigation.js'), 'utf8');

function navigation({ storage, signedIn = true } = {}) {
    function element() {
        const listeners = {};
        const classes = new Set();
        return {
            addEventListener(name, listener) { (listeners[name] ??= []).push(listener); },
            emit(name, event = {}) {
                let prevented = false;
                const data = { preventDefault() { prevented = true; }, ...event };
                for (const fn of listeners[name] || []) fn(data);
                return prevented;
            },
            classList: {
                toggle(name, on) { if (on) classes.add(name); else classes.delete(name); },
                contains: name => classes.has(name),
            },
            setAttribute(name, value) { this[name] = value; },
        };
    }
    const root = element(), trigger = element(), panel = element(), document = element();
    const window = Object.assign(element(), { innerWidth: 1280, innerHeight: 720 });
    root.querySelector = () => trigger;
    root.contains = target => [root, trigger, panel].includes(target);
    root.closest = () => ({ getBoundingClientRect: () => ({ bottom: 80 }) });
    panel.style = { setProperty(name, value) { this[name] = value; } };
    trigger.focus = () => { document.activeElement = trigger; };
    const mobile = element(), desktop = element();
    document.body = element();
    document.querySelectorAll = selector => signedIn && selector === '[data-elder-mode]' ? [mobile, desktop] : [];
    document.getElementById = id => signedIn && ({ appMoreMenu: root, appMegaMenu: panel })[id];
    const timers = new Set();
    window.setTimeout = fn => { timers.add(fn); return fn; };
    window.clearTimeout = fn => timers.delete(fn);
    const tick = () => { for (const fn of timers) fn(); timers.clear(); };
    vm.runInNewContext(script, { document, window, localStorage: storage });
    function check(open) {
        assert.equal(root.classList.contains('is-open'), open);
        assert.equal(trigger['aria-expanded'], String(open));
        assert.equal(panel['aria-hidden'], String(!open));
    }
    return { root, trigger, panel, document, window, tick, check, mobile, desktop };
}

test('悬停可取消延迟关闭，点击固定后只有主动收起或离开才能关闭', () => {
    const { root, trigger, document, tick, check } = navigation();
    root.emit('mouseenter');
    root.emit('mouseleave');
    root.emit('mouseenter');
    tick();
    check(true);
    root.emit('mouseleave');
    tick();
    check(false);
    trigger.emit('click');
    root.emit('mouseleave');
    tick();
    check(true);
    document.emit('pointerdown', { target: trigger });
    check(true);
    document.emit('pointerdown', { target: document });
    check(false);
    trigger.emit('click');
    check(true);
    trigger.emit('click');
    check(false);
});

test('Escape 只接管已打开的菜单并把焦点交还触发器', () => {
    const { trigger, document, check } = navigation();
    assert.equal(document.emit('keydown', { key: 'Escape' }), false);
    assert.equal(document.activeElement, undefined);
    trigger.focus();
    trigger.emit('click');
    assert.equal(document.emit('keydown', { key: 'Escape' }), true);
    check(false);
    assert.equal(document.activeElement, trigger);
});

test('离开菜单时收起，不打断内部链接或未知焦点的鼠标点击', () => {
    const { root, panel, trigger, document, tick, check } = navigation();
    trigger.emit('click');
    root.emit('focusout', { relatedTarget: panel });
    root.emit('focusout', { relatedTarget: null });
    tick();
    check(true);
    root.emit('focusout', { relatedTarget: document });
    check(false);
    trigger.emit('click');
    root.emit('keydown', { key: 'Tab' });
    document.activeElement = panel;
    tick();
    check(true);
    root.emit('keydown', { key: 'Tab' });
    document.activeElement = document;
    tick();
    check(false);
});

test('菜单随窗口可见高度变化，切到手机后不再保留固定展开状态', () => {
    const { window, trigger, panel, check } = navigation();
    trigger.emit('click');
    assert.equal(panel.style['--app-menu-room'], '616px');
    window.innerHeight = 380;
    window.emit('resize');
    assert.equal(panel.style['--app-menu-room'], '276px');
    window.innerWidth = 390;
    window.emit('resize');
    check(false);
});

test('悬停时移走鼠标不隐藏键盘焦点，Escape 不抢占外部输入框', () => {
    const { root, panel, document, tick, check } = navigation();
    root.emit('mouseenter');
    document.activeElement = panel;
    root.emit('mouseleave');
    tick();
    check(true);
    const input = {};
    document.activeElement = input;
    assert.equal(document.emit('keydown', { key: 'Escape' }), false);
    assert.equal(document.activeElement, input);
    check(false);
});

test('手机与桌面同步切换字号，重开页面按原有键恢复', () => {
    const saved = new Map([['elderMode', '1']]);
    const storage = {
        getItem: key => saved.get(key),
        setItem: (key, value) => saved.set(key, value),
        removeItem: key => saved.delete(key),
    };
    const { document, mobile, desktop } = navigation({ storage });
    assert.equal(document.body.classList.contains('elder-mode'), true);
    assert.ok(mobile.checked && desktop.checked);
    mobile.checked = false;
    mobile.emit('change');
    assert.equal(desktop.checked, false);
    assert.equal(saved.has('elderMode'), false);
    desktop.checked = true;
    desktop.emit('change');
    assert.equal(saved.get('elderMode'), '1');
    assert.equal(mobile.checked, true);
    const anonymous = navigation({ storage, signedIn: false });
    assert.equal(anonymous.document.body.classList.contains('elder-mode'), true);
});

test('浏览器拒绝存储时仍能临时切换大字和使用菜单', () => {
    const denied = () => { throw new Error('blocked'); };
    const { document, mobile, desktop, trigger, check } = navigation({
        storage: { getItem: denied, setItem: denied, removeItem: denied },
    });
    mobile.checked = true;
    mobile.emit('change');
    assert.ok(desktop.checked && document.body.classList.contains('elder-mode'));
    desktop.checked = false;
    desktop.emit('change');
    assert.equal(mobile.checked, false);
    assert.equal(document.body.classList.contains('elder-mode'), false);
    trigger.emit('click');
    check(true);
});

(function () {
    const toggles = document.querySelectorAll('[data-elder-mode]');
    const key = 'elderMode';

    function apply(enabled) {
        document.body.classList.toggle('elder-mode', enabled);
        toggles.forEach(input => { input.checked = enabled; });
    }

    let saved = false;
    try {
        saved = localStorage.getItem(key) === '1';
    } catch {
        // 浏览器禁用本机存储时，仍能在当前页面切换。
    }
    apply(saved);
    toggles.forEach(input => input.addEventListener('change', () => {
        apply(input.checked);
        try {
            if (input.checked) localStorage.setItem(key, '1');
            else localStorage.removeItem(key);
        } catch {
            // 保存失败不撤销已应用的字号。
        }
    }));
})();

(function () {
    const root = document.getElementById('appMoreMenu');
    if (!root) return;
    const trigger = root.querySelector('[data-nav-more-trigger="desktop"]');
    const panel = document.getElementById('appMegaMenu');
    if (!trigger || !panel) return;

    const navbar = root.closest('.navbar') || root;
    let closeTimer;
    let pinned = false;

    function fitPanel() {
        const room = window.innerHeight - navbar.getBoundingClientRect().bottom - 24;
        panel.style.setProperty('--app-menu-room', Math.max(0, room) + 'px');
    }

    function setOpen(open) {
        window.clearTimeout(closeTimer);
        if (open) fitPanel();
        else pinned = false;
        root.classList.toggle('is-open', open);
        trigger.setAttribute('aria-expanded', String(open));
        panel.setAttribute('aria-hidden', String(!open));
    }

    root.addEventListener('mouseenter', () => setOpen(true));
    root.addEventListener('mouseleave', () => {
        if (pinned) return;
        closeTimer = window.setTimeout(() => {
            if (!root.contains(document.activeElement)) setOpen(false);
        }, 120);
    });
    trigger.addEventListener('click', () => {
        pinned = !pinned;
        setOpen(pinned);
    });

    function closeOutside(target) {
        if (target && !root.contains(target)) setOpen(false);
    }

    document.addEventListener('pointerdown', event => closeOutside(event.target));
    root.addEventListener('focusout', event => closeOutside(event.relatedTarget));
    root.addEventListener('keydown', event => {
        // 有的浏览器点链接时不提供新焦点，只在 Tab 后补查，避免提前隐藏链接。
        if (event.key === 'Tab') window.setTimeout(() => closeOutside(document.activeElement), 0);
    });
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && root.classList.contains('is-open')) {
            const ownsFocus = root.contains(document.activeElement);
            setOpen(false);
            if (ownsFocus) {
                event.preventDefault();
                trigger.focus();
            }
        }
    });
    window.addEventListener('resize', () => {
        if (!root.classList.contains('is-open')) return;
        if (window.innerWidth < 992) setOpen(false);
        else fitPanel();
    });
})();

(() => {
    'use strict';

    const page = document.getElementById('pairWorkbench');
    if (!page) return;

    async function submitEvent(button, eventType, meta) {
        const token = document.querySelector('meta[name="csrf-token"]')?.getAttribute('content');
        if (!token) return false;

        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        let timer;
        try {
            const timeout = new Promise(resolve => {
                timer = window.setTimeout(() => {
                    controller?.abort();
                    resolve(false);
                }, 12000);
            });
            const receipt = fetch(page.dataset.eventsUrl, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRF-Token': token},
                signal: controller?.signal,
                body: JSON.stringify({
                    event_type: eventType,
                    source: 'web',
                    pair_id: Number(button.dataset.pairId) || null,
                    member_id: Number(button.dataset.memberId) || null,
                    meta
                })
            }).then(async response => response.ok && (await response.json())?.success === true);
            // 超时后的回执不影响重试。接口成功仅表示已接收这次提交。
            return await Promise.race([receipt, timeout]);
        } catch {
            return false;
        } finally {
            window.clearTimeout(timer);
        }
    }

    async function copyReminder(button, status) {
        const details = document.getElementById(button.getAttribute('aria-controls'));
        const source = details?.querySelector('textarea');
        if (!source) {
            status.textContent = '无法读取原文，请刷新后重试';
            button.removeAttribute('aria-disabled');
            return;
        }
        let copied = false;
        try {
            copied = await window.CWClipboard?.copyText(source.value);
        } catch {
            // 剪贴板不可用时，保留可交给用户手动复制的同一份原文。
        }
        if (!copied) {
            details.open = true;
            status.textContent = '请手动复制下方选中的原文';
            button.removeAttribute('aria-disabled');
            source.focus();
            source.select();
            return;
        }

        status.textContent = '已复制';
        button.classList.add('btn-success');
        window.setTimeout(() => {
            status.textContent = '';
            button.classList.remove('btn-success');
            button.removeAttribute('aria-disabled');
        }, 1200);
        // 剪贴板已写入，埋点延迟或失败均不改变用户看到的复制结果。
        void submitEvent(button, 'template_copy', {alert_kind: button.dataset.alertKind || ''});
    }

    async function submitFeedback(button, status) {
        status.textContent = '提交中…';
        const accepted = await submitEvent(button, 'feedback_submitted', {kind: button.dataset.kind});
        if (accepted) {
            status.textContent = '已提交';
            button.classList.add('btn-success');
        } else {
            status.textContent = '未收到确认，可重试';
            button.removeAttribute('aria-disabled');
        }
    }

    page.querySelectorAll('.copy-reminder, .feedback-btn').forEach(button => {
        const status = document.getElementById(button.getAttribute('aria-describedby'));
        button.addEventListener('click', () => {
            if (button.getAttribute('aria-disabled') === 'true') return;
            // 保留键盘焦点，同时拦住重复点击和连续回车。
            button.setAttribute('aria-disabled', 'true');
            return button.classList.contains('copy-reminder')
                ? copyReminder(button, status)
                : submitFeedback(button, status);
        });
    });

    const countdowns = page.querySelectorAll('.countdown');
    function updateCountdowns() {
        const now = new Date();
        countdowns.forEach(counter => {
            const deadline = new Date(now);
            deadline.setHours(Number(counter.dataset.deadlineHour || 20), 0, 0, 0);
            if (deadline < now) deadline.setDate(deadline.getDate() + 1);
            const minutes = Math.floor((deadline - now) / 60000);
            counter.textContent = `${Math.floor(minutes / 60)}小时${minutes % 60}分钟`;
        });
    }
    if (countdowns.length) {
        updateCountdowns();
        window.setInterval(updateCountdowns, 60000);
    }

    const list = document.getElementById('altContactList');
    const nameInput = document.getElementById('altContactName');
    const phoneInput = document.getElementById('altContactPhone');
    const add = document.getElementById('addAltContact');
    const contactStatus = document.getElementById('altContactStatus');
    const storageKey = 'heat_action_alt_contacts';
    let contacts;
    try {
        const raw = localStorage.getItem(storageKey);
        contacts = raw === null ? [] : JSON.parse(raw);
        if (!Array.isArray(contacts) || !contacts.every(item => item && typeof item === 'object' && !Array.isArray(item))) {
            throw new Error('联系人格式错误');
        }
    } catch {
        // 无法读取已有内容时不覆盖它，也不影响上面的复制和反馈操作。
        contactStatus.textContent = '无法读取本机联系人，请检查浏览器存储后刷新。';
        add.disabled = true;
        return;
    }

    function saveContacts(next) {
        try {
            localStorage.setItem(storageKey, JSON.stringify(next));
        } catch {
            contactStatus.textContent = '未保存更改，请检查浏览器存储后重试。';
            return false;
        }
        contacts = next;
        contactStatus.textContent = '';
        renderContacts();
        return true;
    }

    function renderContacts() {
        list.replaceChildren();
        if (!contacts.length) {
            const empty = document.createElement('li');
            empty.className = 'list-group-item px-0 text-muted small';
            empty.textContent = '暂无本地联系人';
            list.appendChild(empty);
            return;
        }
        contacts.forEach((contact, index) => {
            const row = document.createElement('li');
            row.className = 'list-group-item px-0 d-flex justify-content-between align-items-center';
            const text = document.createElement('div');
            const name = document.createElement('strong');
            name.textContent = contact.name || '联系人';
            const phone = document.createElement('div');
            phone.className = 'text-muted small';
            phone.textContent = contact.phone || '';
            text.appendChild(name);
            text.appendChild(phone);
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.className = 'btn btn-sm btn-outline-danger';
            remove.textContent = '删除';
            remove.addEventListener('click', () => saveContacts(contacts.filter((_, position) => position !== index)));
            row.appendChild(text);
            row.appendChild(remove);
            list.appendChild(row);
        });
    }

    renderContacts();
    add.addEventListener('click', () => {
        const name = nameInput.value.trim();
        const phone = phoneInput.value.trim();
        if ((!name && !phone) || !saveContacts([...contacts, {name, phone}])) return;
        nameInput.value = '';
        phoneInput.value = '';
    });
})();

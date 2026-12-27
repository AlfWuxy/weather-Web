(() => {
    'use strict';

    function isContact(value) {
        return value !== null && typeof value === 'object' && !Array.isArray(value)
            && (value.name === undefined || typeof value.name === 'string')
            && (value.phone === undefined || typeof value.phone === 'string');
    }

    function openContacts(key, emptyValue, isValid, button, status) {
        let raw;
        let value;
        try {
            raw = localStorage.getItem(key);
            value = raw === null ? emptyValue : JSON.parse(raw);
            if (!isValid(value)) throw new TypeError();
        } catch {
            status.textContent = '无法读取本机联系人，请检查浏览器存储后刷新。';
            button.disabled = true;
            return null;
        }

        return {
            value,
            save(next) {
                try {
                    // 其他页面可能已经更新联系人，保留新记录和本页草稿。
                    if (localStorage.getItem(key) !== raw) {
                        status.textContent = '本机联系人已变更，本次未保存。请刷新后核对。';
                        return false;
                    }
                    const encoded = JSON.stringify(next);
                    localStorage.setItem(key, encoded);
                    raw = encoded;
                    this.value = next;
                } catch {
                    status.textContent = '未保存更改，请检查浏览器存储后重试。';
                    return false;
                }
                status.textContent = '';
                return true;
            }
        };
    }

    function bindSingleContact() {
        const nameInput = document.getElementById('localContactName');
        const phoneInput = document.getElementById('localContactPhone');
        const saveButton = document.getElementById('saveLocalContact');
        const status = document.getElementById('localContactStatus');
        if (!nameInput || !phoneInput || !saveButton || !status) return;
        const contact = openContacts('heat_action_contact', {}, isContact, saveButton, status);
        if (!contact) return;

        // 浏览器可能已恢复一份草稿，两栏一起回填才能避免混用两个人的信息。
        if (!nameInput.value && !phoneInput.value) {
            nameInput.value = contact.value.name ?? '';
            phoneInput.value = contact.value.phone ?? '';
        }
        const savedMessage = '已保存到本机。';
        const clearSavedMessage = () => {
            if (status.textContent === savedMessage) status.textContent = '';
        };
        nameInput.addEventListener('input', clearSavedMessage);
        phoneInput.addEventListener('input', clearSavedMessage);
        saveButton.addEventListener('click', () => {
            const next = {...contact.value, name: nameInput.value, phone: phoneInput.value};
            if (contact.save(next)) status.textContent = savedMessage;
        });
        status.textContent = '';
        saveButton.disabled = false;
    }

    bindSingleContact();
})();

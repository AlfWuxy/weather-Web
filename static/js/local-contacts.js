(() => {
    'use strict';

    function isContact(value) {
        return value !== null && typeof value === 'object' && !Array.isArray(value)
            && (value.name === undefined || typeof value.name === 'string')
            && (value.phone === undefined || typeof value.phone === 'string');
    }

    function isContactList(value) {
        return Array.isArray(value) && value.every(member =>
            isContact(member) && (member.name?.trim() || member.phone?.trim()));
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

    function bindContactList() {
        const list = document.getElementById('altContactList');
        const nameInput = document.getElementById('altContactName');
        const phoneInput = document.getElementById('altContactPhone');
        const add = document.getElementById('addAltContact');
        const status = document.getElementById('altContactStatus');
        if (!list || !nameInput || !phoneInput || !add || !status) return;
        const contacts = openContacts('heat_action_alt_contacts', [], isContactList, add, status);
        if (!contacts) return;

        function renderContacts() {
            list.replaceChildren();
            if (!contacts.value.length) {
                const empty = document.createElement('li');
                empty.className = 'list-group-item px-0 text-muted small';
                empty.textContent = '暂无本地联系人';
                list.appendChild(empty);
                return;
            }
            contacts.value.forEach(contact => {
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
                remove.addEventListener('click', () => {
                    const next = contacts.value.filter(member => member !== contact);
                    if (next.length === contacts.value.length) return;
                    if (contacts.save(next)) renderContacts();
                });
                row.appendChild(text);
                row.appendChild(remove);
                list.appendChild(row);
            });
        }

        renderContacts();
        add.addEventListener('click', () => {
            const name = nameInput.value.trim();
            const phone = phoneInput.value.trim();
            if (!name && !phone) return;
            if (!contacts.save([...contacts.value, {name, phone}])) return;
            nameInput.value = '';
            phoneInput.value = '';
            renderContacts();
        });
        status.textContent = '';
        add.disabled = false;
    }

    bindSingleContact();
    bindContactList();
})();

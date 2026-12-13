/* 短码页和大字页只凭明确的服务端回执更新按钮。跳转、超时都无法代表已记录。 */
(function () {
    'use strict';
    const root = document.getElementById('elderThreeButtons');
    if (!root || typeof fetch !== 'function' || typeof AbortController !== 'function') return;
    const csrf = root.querySelector('input[name="csrf_token"]');
    const help = document.getElementById('helpWaitNote');
    const feedback = document.getElementById('elderWriteStatus');
    const teach = document.getElementById('teachbackPanel');
    const choose = document.getElementById('btnShowChecklist');
    const checklist = document.getElementById('selfReportForm');
    const binding = root.dataset.careRef ? {care_ref: root.dataset.careRef} :
        {short_code: root.dataset.shortCode || '', token: root.dataset.token || ''};
    const plan = root.dataset.planRef ? {plan_ref: root.dataset.planRef} : {};
    const write = async function (url, content) {
        const controller = new AbortController();
        const timer = setTimeout(function () { controller.abort(); }, 12000);
        try {
            const response = await fetch(url, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'X-Requested-With': 'fetch',
                    'X-CSRF-Token': csrf ? csrf.value : ''
                },
                body: JSON.stringify(Object.assign({}, binding, content)),
                redirect: 'error',
                mode: 'same-origin',
                cache: 'no-store',
                referrerPolicy: 'no-referrer',
                signal: controller.signal
            });
            if (!response.ok || response.redirected ||
                (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase() !== 'application/json') return null;
            const data = await response.json();
            return data && data.ok === true && data.state && data.state.unknown === false ? data : null;
        } catch (_) {
            return null;
        } finally {
            clearTimeout(timer);
        }
    };

    function tell(element, text, ok) {
        element.classList.remove('d-none', 'alert-info', 'alert-warning', 'alert-success', 'is-acked');
        element.classList.add(ok ? 'alert-success' : 'alert-warning');
        if (element === help && ok) element.classList.add('is-acked');
        element.textContent = text;
    }

    function handle(form, action) {
        if (!form) return;
        const button = form.querySelector('button[type="submit"]');
        if (!button) return;
        form.addEventListener('submit', async function (event) {
            event.preventDefault();
            if (button.disabled) return;
            button.disabled = true;
            try { await action(form.getAttribute('action')); }
            finally { button.disabled = false; }
        });
    }

    function confirmWrite(data, field, text) {
        const ok = Boolean(data && data.state[field] === true);
        tell(feedback, ok ? text : '本次记录未能确认，请重新打开页面再试。', ok);
        return ok;
    }

    handle(root.querySelector('.elder-understood-form'), async function (url) {
        if (confirmWrite(await write(url, {}), 'understood', '已记下“我看懂了”，可以选一件接下来要做的事。') && teach) {
            teach.classList.remove('d-none');
        }
    });
    handle(root.querySelector('.elder-select-form'), async function (url) {
        const selected = root.querySelector('input[name="action_id"]:checked');
        const id = selected ? selected.value : 'undecided';
        confirmWrite(await write(url, {...plan, action_id: id}), 'action_selected', '已记录选择。完成后再勾选做到的项目。');
    });
    if (choose && checklist) {
        choose.addEventListener('click', function () { checklist.classList.remove('d-none'); });
    }
    handle(checklist, async function (url) {
        const checked = Array.from(checklist.querySelectorAll('input[name="actions_done"]:checked'), item => item.value);
        if (!checked.length && checklist.querySelector('input[name="actions_done"]')) {
            tell(feedback, '请先勾选做到了哪些事。', false);
            return;
        }
        const data = await write(url, {...plan, actions_done: checked});
        if (data && Number.isInteger(data.actions_done_count) && data.actions_done_count < checked.length) {
            tell(feedback, '清单已变化，未能确认全部项目。请重新打开行动页查看。', false);
            return;
        }
        confirmWrite(data, 'self_reported', '已记录本次完成情况。');
    });

    // 每次只问同一轮求助。旧请求的晚到响应不得覆盖新请求，失败也不能用旧确认补上。
    let generation = 0;
    let timer = null;
    const waits = [15000, 45000, 120000, 300000, 300000, 300000];
    const pendingText = '已记录求助，尚未收到确认。需要马上帮助时，请直接打电话。';
    const failText = '这次求助是否记下还不能确认。请马上直接打电话联系，需要急救请拨 120。';
    function validDay(day) {
        if (typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return false;
        const date = new Date(day + 'T00:00:00Z');
        return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === day;
    }
    function apply(data, expected, turn, poll, day) {
        if (turn !== generation) return;
        if (!data || data.state.help_requested !== true ||
            typeof data.state.help_acknowledged !== 'boolean' ||
            !validDay(data.day) || (expected && day !== data.day) ||
            ('closed' in data.state && typeof data.state.closed !== 'boolean') ||
            (data.state.closed && !data.state.help_acknowledged) ||
            typeof data.help_ref !== 'string' || !/^[a-f0-9]{32}$/.test(data.help_ref) ||
            (expected && expected !== data.help_ref)) {
            tell(help, expected ? '无法核实本次求助是否有人确认。请直接打电话，不要等网页回复。' : failText, false);
            return;
        }
        if (data.state.closed) {
            tell(help, '照护人已确认收到，并将这次求助标为已处理。仍需帮助时请直接打电话，也可以再次求助。', true);
            return;
        }
        if (data.state.help_acknowledged) {
            tell(help, '照护人已确认收到，请再核实谁能来帮忙。', true);
            // 兼容只报告确认的旧端。新版在原有次数上限内继续核对同一轮是否结案。
            if (data.state.closed === undefined) return;
        } else {
            tell(help, pendingText, false);
        }
        if (poll < waits.length && root.dataset.stateUrl) {
            timer = setTimeout(async function () {
                if (generation !== turn) return;
                const reply = await write(root.dataset.stateUrl, {help_ref: data.help_ref, day: data.day});
                apply(reply, data.help_ref, turn, poll + 1, data.day);
            }, waits[poll]);
        }
    }
    handle(root.querySelector('.elder-help-form'), async function (url) {
        clearTimeout(timer);
        const turn = ++generation;
        tell(help, '正在确认本次求助记录。需要马上帮助时，请直接打电话。', false);
        apply(await write(url, {}), null, turn, 0);
    });
    const initial = root.dataset.helpRef;
    if (initial && root.dataset.stateUrl) {
        const turn = ++generation;
        write(root.dataset.stateUrl, {help_ref: initial, day: root.dataset.helpDay})
            .then(data => apply(data, initial, turn, 0, root.dataset.helpDay));
    }
    window.addEventListener('pagehide', function () { generation++; clearTimeout(timer); });
    window.addEventListener('pageshow', function (event) {
        if (event.persisted && !help.classList.contains('d-none')) {
            tell(help, '页面已恢复，请重新核对求助记录。需要马上帮助时，请直接打电话。', false);
        }
    });
}());

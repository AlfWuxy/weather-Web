/* 出行时段只留在当前页面。两个时段都用同一份县级逐小时预报。 */
(function () {
    'use strict';

    const HOUR = 3600000;
    const SHANGHAI = 8 * HOUR;
    const pad = n => String(n).padStart(2, '0');
    const local = ms => new Date(ms + SHANGHAI);
    const displayTime = ms => pad(local(ms).getUTCHours()) + ':' + pad(local(ms).getUTCMinutes());
    const dateTime = ms => (local(ms).getUTCMonth() + 1) + '月' + local(ms).getUTCDate() + '日 ' + displayTime(ms);
    const range = (a, b) => dateTime(a) + ' 至 ' +
        (local(a).getUTCDate() === local(b).getUTCDate() ? displayTime(b) : dateTime(b));
    const finite = (v, low, high) => Number.isFinite(v) && v >= low && v <= high;
    const optional = (v, low, high) => v === null || finite(v, low, high);

    function timestamp(s) {
        if (typeof s !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+08:00$/.test(s)) return NaN;
        const t = Date.parse(s);
        return Number.isFinite(t) && local(t).toISOString().slice(0, 19) === s.slice(0, 19) ? t : NaN;
    }

    // 取回时间用于限制页面保留时长，不能把它当成上游发布时刻。
    function flagged(value) {
        return ['is_mock', 'is_stale', 'stale', 'is_demo', 'error', 'temperature_estimated']
            .some(k => k in value && value[k] !== false) ||
            ('success' in value && value.success !== true) ||
            ['source', 'data_source'].some(k => k in value && value[k] !== 'Open-Meteo');
    }

    function read(data, count, now) {
        if (![6, 24, 48].includes(count) || !data || typeof data !== 'object' || flagged(data) || data.available !== true ||
            data.schema !== 'duchang-hourly-v1' || data.reference !== 'duchang_county' ||
            data.source !== 'Open-Meteo' || data.issued_at !== null ||
            !finite(data.offset_km, 0, 15) || !Array.isArray(data.timeline) ||
            data.timeline.length !== count || !Number.isFinite(now)) return null;
        const fetched = timestamp(data.generated_at);
        const expires = timestamp(data.expires_at);
        const start = Math.floor(fetched / HOUR) * HOUR;
        if (!Number.isFinite(fetched) || now < fetched || now >= expires ||
            expires !== Math.min(fetched + HOUR / 2, start + HOUR)) return null;
        const rows = [];
        for (const item of data.timeline) {
            const from = start + rows.length * HOUR;
            if (!item || typeof item !== 'object' || flagged(item) || item.condition != null ||
                item.risk_level != null || timestamp(item.time) !== from || timestamp(item.end) !== from + HOUR ||
                !optional(item.temperature, -90, 65) ||
                !optional(item.precipitation_probability, 0, 100) ||
                !optional(item.precipitation_mm, 0, 1000)) return null;
            rows.push({
                from, until: from + HOUR, key: item.time, degrees: item.temperature,
                chance: item.precipitation_probability, mm: item.precipitation_mm
            });
        }
        if (rows.every(r => r.degrees === null && r.chance === null && r.mm === null)) return null;
        return {rows, fetched, expires, offset: data.offset_km};
    }

    // 每一列单独核齐三个小时。若只剩部分整点，可逐行查看，不能报成整段最大值。
    function segment(pack, key) {
        const i = pack.rows.findIndex(r => r.key === key);
        if (i < 1 || i + 3 > pack.rows.length) return null;
        const rows = pack.rows.slice(i, i + 3);
        const all = name => rows.every(r => r[name] !== null);
        const degrees = rows.map(r => r.degrees);
        return {
            rows, start: rows[0].from, end: rows[2].until,
            high: all('degrees') ? Math.max(...degrees) : null,
            low: all('degrees') ? Math.min(...degrees) : null,
            chance: all('chance') ? Math.max(...rows.map(r => r.chance)) : null
        };
    }

    function travel(pack, go, back) {
        const out = go ? segment(pack, go) : null;
        const home = back ? segment(pack, back) : null;
        if ((go && !out) || (back && !home) || (out && home && out.end > home.start)) return null;
        return {out, home};
    }

    if (typeof module === 'object' && module.exports) module.exports = {read, segment, travel, timestamp, range};
    if (typeof document === 'undefined') return;

    function element(tag, text, name) {
        const e = document.createElement(tag);
        if (text != null) e.textContent = text;
        if (name) e.className = name;
        return e;
    }

    const show = (v, suffix) => v === null ? '待核实' : v + suffix;

    function table(rows, caption) {
        const grid = element('table', null, 'hour-table');
        const labels = ['时段', '整点气温', '降水概率', '降水量'];
        grid.append(element('caption', caption));
        const top = grid.createTHead().insertRow();
        for (const label of labels) {
            const h = element('th', label);
            h.scope = 'col';
            top.append(h);
        }
        const body = grid.createTBody();
        for (const r of rows) {
            const tr = body.insertRow();
            const interval = element('th');
            interval.append(element('span', dateTime(r.from).split(' ')[0]),
                element('span', displayTime(r.from) + '–' +
                    (local(r.until).getUTCHours() === 0 ? '次日 ' : '') + displayTime(r.until)));
            interval.scope = 'row';
            tr.append(interval);
            for (const [v, suffix] of [[r.degrees, '°C'], [r.chance, '%'], [r.mm, ' mm']]) {
                const cell = element('td', show(v, suffix), v === null ? 'hour-unknown' : '');
                const heading = element('span', labels[tr.cells.length], 'hour-cell-label');
                heading.setAttribute('aria-hidden', 'true');
                cell.prepend(heading);
                tr.append(cell);
            }
        }
        return grid;
    }

    function trip(title, part) {
        const section = element('section', null, 'hour-trip');
        section.append(element('h4', title));
        if (!part) {
            section.append(element('p', '选好开始时间后，查看这三小时的预报。'));
            return section;
        }
        section.append(element('p', range(part.start, part.end), 'hour-period'));
        const temp = part.low === null ? '部分整点气温待核实' :
            (part.low === part.high ? '三个整点均为 ' + part.high + '°C' :
             '三个整点 ' + part.low + '°C 至 ' + part.high + '°C');
        const rain = part.chance === null ? '降水概率有缺项' : '逐小时降水概率最高 ' + part.chance + '%';
        section.append(element('p', temp + '，' + rain + '。', 'hour-measures'));
        section.append(table(part.rows, title + '的逐小时预报'));
        return section;
    }

    function attach(root) {
        const area = name => root.querySelector('[data-hour="' + name + '"]');
        const count = Number(root.dataset.count);
        if (![6, 24, 48].includes(count)) return;
        const button = area('load');
        const notice = area('notice');
        const output = area('output');
        let packet = null, timer = null, request = null, seq = 0;

        function pause(message) {
            window.clearTimeout(timer);
            packet = null;
            output.hidden = true;
            output.replaceChildren();
            notice.textContent = message;
        }

        function current() {
            if (!packet) return false;
            if (Date.now() < packet.fetched || Date.now() >= packet.expires) {
                pause('这批小时预报已到复查时间，请重新获取并核对行程。');
                return false;
            }
            return true;
        }

        function selector(title) {
            const select = element('select');
            const label = element('label', title);
            label.append(select);
            select.add(new Option('请选择时间', ''));
            let group;
            for (const row of packet.rows.slice(1, -2)) {
                const day = dateTime(row.from).split(' ')[0];
                if (!group || group.label !== day) {
                    group = element('optgroup');
                    group.label = day;
                    select.append(group);
                }
                group.append(new Option(dateTime(row.from), row.key));
            }
            return {label, select};
        }

        function renderTrip() {
            const fields = element('div', null, 'hour-pickers');
            const go = selector('出发时间');
            const back = selector('回家时间');
            fields.append(go.label, back.label);
            const summary = element('div', null, 'hour-columns');
            summary.setAttribute('aria-live', 'polite');
            const message = element('p', '从下一整点开始选，每次看 3 小时。已出门可以只选回家时间。');
            function change() {
                if (!current()) return;
                const parts = travel(packet, go.select.value, back.select.value);
                summary.replaceChildren();
                if (!parts) {
                    summary.append(element('p', '两个时段需要错开。请把回家时间选在出发至少 3 小时后，或只选一个时段。', 'hour-unknown'));
                    return;
                }
                summary.append(trip('出发', parts.out), trip('回家', parts.home));
            }
            for (const f of [go, back]) f.select.addEventListener('change', change);
            output.append(message, fields, summary);
            change();
        }

        function render() {
            if (!current()) return;
            const distance = packet.offset < 0.01 ? '不到 0.01' : '约 ' + packet.offset.toFixed(2);
            notice.textContent = dateTime(packet.fetched) + ' 取回。预报格点距县参考点' + distance +
                ' 公里。到 ' + displayTime(packet.expires) + ' 请重新查看。';
            output.hidden = false;
            if (count !== 6) {
                renderTrip();
                const details = element('details');
                details.append(element('summary', '查看 ' + count + ' 个时段，含当前小时'),
                    table(packet.rows, '从当前小时起的预报'));
                output.append(details);
            } else {
                output.append(table(packet.rows, '当前小时和随后五小时'));
            }
            const expire = () => {
                if (current()) timer = window.setTimeout(expire, Math.max(50, packet.expires - Date.now()));
            };
            expire();
        }

        async function load() {
            if (request) return;
            const id = ++seq;
            const controller = new AbortController();
            request = controller;
            button.disabled = true;
            const timeout = window.setTimeout(() => controller.abort(), 15000);
            pause('正在核对都昌县参考点的小时预报…');
            try {
                const response = await fetch(root.dataset.url + '?hours=' + count, {
                    cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: controller.signal
                });
                const payload = response.ok && await response.json();
                if (seq !== id) return;
                if (controller.signal.aborted) {
                    pause('小时预报读取超时，请稍后重试。');
                    return;
                }
                packet = payload && payload.success === true && read(payload.data, count, Date.now());
                if (packet) {
                    render();
                    button.textContent = '重新获取小时预报';
                } else {
                    pause('小时资料暂未核实。请另查当地预报和正式预警，再确认接送时间。');
                }
            } catch {
                if (seq === id) pause('小时预报暂时取不到，请稍后重试并另查当地预警。');
            } finally {
                window.clearTimeout(timeout);
                if (seq === id) {
                    request = null;
                    button.disabled = false;
                }
            }
        }

        button.hidden = false;
        button.addEventListener('click', load);
        document.addEventListener('visibilitychange', current);
        window.addEventListener('pageshow', current);
        window.addEventListener('pagehide', () => {
            seq++;
            if (request) request.abort();
            request = null;
            button.disabled = false;
            pause('页面已离开，请重新获取小时预报。');
        });
        if (count === 6) load();
    }
    document.querySelectorAll('[data-hour-reference]').forEach(attach);
})();

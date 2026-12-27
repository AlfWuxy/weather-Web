/* 时间比较只发生在本页。查询按公开点去重，不上传行程或使用设备定位。 */
(function () {
    'use strict';

    const HOUR = 3600000;
    const COUNT = 48;
    const OFFSET = 8 * HOUR;
    const FIELDS = {
        temperature: ['气温', '°C', -90, 65],
        relative_humidity: ['湿度', '%', 0, 100],
        apparent_temperature: ['体感', '°C', -120, 100],
        wind_speed_ms: ['风速', 'm/s', 0, 150],
        precipitation_mm: ['降水量', 'mm', 0, 1000],
        precipitation_probability: ['降水概率', '%', 0, 100]
    };
    const names = Object.keys(FIELDS);
    const keysOf = (value, keys) => Boolean(value && typeof value === 'object' && !Array.isArray(value) &&
        Object.keys(value).length === keys.length && keys.every(k => Object.prototype.hasOwnProperty.call(value, k)));
    const finite = (value, low, high) => Number.isFinite(value) && value >= low && value <= high;
    const hourStart = ms => Math.floor(ms / HOUR) * HOUR;
    const local = ms => new Date(ms + OFFSET);
    const pad = n => String(n).padStart(2, '0');
    const clock = ms => pad(local(ms).getUTCHours()) + ':' + pad(local(ms).getUTCMinutes());
    const date = ms => (local(ms).getUTCMonth() + 1) + '月' + local(ms).getUTCDate() + '日';
    const at = ms => date(ms) + ' ' + clock(ms);
    const period = (a, b) => at(a) + ' 至 ' + (date(a) === date(b) ? clock(b) : at(b));
    const key = ms => local(ms).toISOString().slice(0, 19) + '+08:00';

    function timestamp(s) {
        if (typeof s !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+08:00$/.test(s)) return NaN;
        const t = Date.parse(s);
        return Number.isFinite(t) && key(t) === s ? t : NaN;
    }

    function read(data, reference, now) {
        if (!keysOf(data, ['schema', 'reference', 'source', 'issued_at', 'units', 'fetched_at',
            'expires_at', 'grid_lon', 'grid_lat', 'offset_km', 'timeline']) ||
            data.schema !== 'duchang-trip-v2' || data.source !== 'Open-Meteo' ||
            typeof reference !== 'string' || !/^[a-z]{4,16}$/.test(reference) || data.reference !== reference ||
            data.issued_at !== null || !keysOf(data.units, names) ||
            names.some(name => data.units[name] !== FIELDS[name][1]) ||
            !finite(data.grid_lon, 115.85, 116.8) || !finite(data.grid_lat, 28.9, 29.8) ||
            !finite(data.offset_km, 0, 15) || !Array.isArray(data.timeline) ||
            data.timeline.length !== COUNT || !Number.isFinite(now)) return null;
        const fetched = timestamp(data.fetched_at);
        const start = hourStart(fetched);
        const expires = timestamp(data.expires_at);
        if (!Number.isFinite(fetched) || now < fetched || now >= expires ||
            expires !== Math.min(fetched + HOUR / 2, start + HOUR)) return null;
        let anyValue = false;
        for (let i = 0; i < COUNT; i++) {
            const row = data.timeline[i];
            const t = start + i * HOUR;
            if (!keysOf(row, ['time', 'end', ...names]) ||
                timestamp(row.time) !== t || timestamp(row.end) !== t + HOUR) return null;
            for (const field of names) {
                const v = row[field];
                if (v === null) continue;
                if (!finite(v, FIELDS[field][2], FIELDS[field][3])) return null;
                anyValue = true;
            }
        }
        if (!anyValue) return null;
        return {
            reference, fetched, start, expires, served: now, offset: data.offset_km,
            grid: [data.grid_lon, data.grid_lat].join(','), rows: data.timeline
        };
    }

    function received(payload, reference, header) {
        // 服务端按本次响应重新验时。取回时间可能属于缓存，不能拿来充当送出时间。
        if (!keysOf(payload, ['success', 'data']) || payload.success !== true ||
            typeof header !== 'string' || !/^[1-9]\d{12}$/.test(header)) return null;
        return read(payload.data, reference, Number(header));
    }

    function elapsedClock(host) {
        // 从发起请求起计时。设备的绝对日期不可信，只用时差。休眠时单调时钟可能暂停，
        // 每段保留两个时钟中经过较长的一段，调慢设备时间也不能把剩余期限拨回去。
        let wall = host.Date.now(), tick = host.performance?.now?.(), elapsed = 0;
        return () => {
            const nextWall = host.Date.now(), nextTick = host.performance?.now?.();
            if (![tick, wall, nextWall, nextTick].every(Number.isFinite) || nextTick < tick) return Infinity;
            elapsed += Math.max(nextWall - wall, nextTick - tick);
            wall = nextWall;
            tick = nextTick;
            return elapsed;
        };
    }

    function batchWindow(data, elapsed) {
        const packets = data.filter(Boolean);
        if (!packets.length) return null;
        // 两处并行，从共同的请求起点保守扣除传输和等待时间，晚来的响应不能给早到的续期。
        const served = Math.max(...packets.map(p => p.served));
        const estimate = () => served + Math.ceil(elapsed());
        const now = estimate();
        const valid = packets.filter(p => now >= p.fetched && now < p.expires);
        if (!valid.length) return null;
        const expires = Math.min(...valid.map(p => p.expires));
        return {valid, expires, remaining: () => expires - estimate()};
    }

    function tomorrowPair(start, farm) {
        // 只在当前核验小时内使用快捷时段，跨北京零点前后分别取下一自然日。
        const nextDay = (Math.floor((start + OFFSET) / (24 * HOUR)) + 1) * 24 * HOUR - OFFSET;
        return (farm ? [6, 9] : [8, 16]).map(h => key(nextDay + h * HOUR));
    }

    function segment(packet, time, size) {
        if (!packet || ![1, 2, 3].includes(size)) return null;
        const i = packet.rows.findIndex(row => row.time === time);
        if (i < 1 || i + size > COUNT) return null;
        const rows = packet.rows.slice(i, i + size);
        const stats = {};
        for (const field of names) {
            const values = rows.map(row => row[field]);
            // 有缺项则取消该项的极值，但保留其他字段及逐小时原值。
            stats[field] = values.includes(null) ? null : {low: Math.min(...values), high: Math.max(...values)};
        }
        return {start: timestamp(rows[0].time), end: timestamp(rows[size - 1].end), rows, stats};
    }

    function travel(a, b, outTime, homeTime, size) {
        const out = segment(a, outTime, size);
        const home = segment(b, homeTime, size);
        if ((outTime && !out) || (homeTime && !home) || (out && home &&
            (a.start !== b.start || home.start < out.end))) return null;
        return {out, home};
    }

    const show = (n, unit) => n === null ? '待核实' : n + (unit === 'mm' || unit === 'm/s' ? ' ' : '') + unit;

    function compare(parts) {
        if (!parts) return '请让两段时间错开。往返间隔短时，可把每段改为 1 小时。';
        if (!parts.out && !parts.home) return '请选择出门或回家的时间。';
        if (!parts.out) return '只看回家这段。';
        if (!parts.home) return '现在只看出门这段。再选回家时间，就能比较两段天气。';
        const a = parts.out.stats, b = parts.home.stats;
        const lines = [];
        for (const [field, pick, what, unit] of [
            ['apparent_temperature', 'low', '最低体感', '°C'],
            ['apparent_temperature', 'high', '最高体感', '°C'],
            ['wind_speed_ms', 'high', '最大整点风速', 'm/s'],
            ['precipitation_mm', 'high', '单小时最大降水量', 'mm']
        ]) {
            if (what === '最高体感' && (parts.out.rows.length === 1 || !a[field] || !b[field])) continue;
            const label = what === '最低体感' && parts.out.rows.length === 1 ? '体感' : what;
            if (!a[field] || !b[field]) {
                lines.push((field === 'apparent_temperature' ? '体感' : label) + '有缺项');
                continue;
            }
            const delta = Math.round((b[field][pick] - a[field][pick]) * 100) / 100;
            if (delta === 0) continue;
            const isAmount = field === 'precipitation_mm';
            lines.push(label + (isAmount ? (delta > 0 ? '多' : '少') : (delta > 0 ? '高' : '低')) +
                ' ' + show(Math.abs(delta), unit));
        }
        const prob = 'precipitation_probability';
        if (!a[prob] || !b[prob]) lines.push('降水概率有缺项');
        else if (a[prob].high !== b[prob].high) {
            lines.push('最高小时降水概率从 ' + a[prob].high + '% 到 ' + b[prob].high + '%');
        }
        return lines.length ? '回家时和出门时相比，' + lines.join('，') + '。' :
            '两段的体感高低值、最高整点风速、最大小时降水量和最高小时降水概率相同。各整点仍可能有差异。';
    }

    function farmPair(packet, first, next, size) {
        // 两段是同地同批次的备选方案，不相加。可以提前、推后或部分重叠。
        if (!packet || ![1, 2, 3].includes(size)) return null;
        const out = segment(packet, first, size);
        const home = segment(packet, next, size);
        if ((first && !out) || (next && !home) || (first && first === next)) return null;
        return {out, home};
    }

    function farmSummary(parts, goal) {
        if (!parts) return '请设两个不同的开工时间，并确认每段都在预报范围内。';
        if (!parts.out || !parts.home) return '请把原定和备选两个开工时间选齐。';
        if (!['heat', 'cold'].includes(goal)) return '请先选择比较最高体感还是最低体感。';
        const a = parts.out.stats, b = parts.home.stats;
        const hot = goal === 'heat';
        const pick = hot ? 'high' : 'low';
        const title = (hot ? '最高' : '最低') + '体感';
        const key = 'apparent_temperature';
        const lines = [];
        const changes = [];
        // 逐项比较，不合成“安全时长”。湿度没有单调的优劣方向，在原始时段中显示。
        const difference = (field, side) => Math.round(100 * (b[field][side] - a[field][side])) / 100;
        let improved = false, mixed = false;
        if (a[key] && b[key]) {
            const delta = difference(key, pick);
            improved = hot ? delta < 0 : delta > 0;
            const value = delta ? (delta > 0 ? '高' : '低') + ' ' + Math.abs(delta) + '°C' : '基本持平';
            lines.push('换到备选时段，' + title + value + '。');
        }
        for (const [field, side, label, unit] of [
            ['temperature', pick, hot ? '最高气温' : '最低气温', '°C'],
            ['wind_speed_ms', 'high', '最大整点风速', ' m/s'],
            ['precipitation_mm', 'high', '单小时最大降水量', ' mm'],
            ['precipitation_probability', 'high', '最高小时降水概率', '%']
        ]) {
            if (!a[field] || !b[field]) continue;
            const delta = difference(field, side);
            if (!delta) continue;
            const contrary = field === 'temperature' && !hot ? delta < 0 : delta > 0;
            mixed = mixed || contrary;
            changes.push(label + '从 ' + a[field][side] + unit + ' 到 ' + b[field][side] + unit);
        }
        if (parts.out.rows.length > 1 && a.precipitation_mm && b.precipitation_mm) {
            // 先累加每个小时各自的降水量，概率不能相加。
            const total = part => Math.round(part.rows.reduce((s, row) => s + row.precipitation_mm, 0) * 100) / 100;
            const initial = total(parts.out), alternative = total(parts.home);
            if (initial !== alternative) {
                changes.push('时段总降水量从 ' + initial + ' mm 到 ' + alternative + ' mm');
                mixed = mixed || alternative > initial;
            }
        }
        if (changes.length) lines.push(changes.join('，') + '。');
        const missing = names.filter(k => !a[k] || !b[k]).map(k => FIELDS[k][0]);
        if (missing.length) lines.push(missing.join('、') + '有缺项，请另查预报。');
        if (improved && mixed) lines.push('几项变化方向不同，换时间前要一起核对。');
        return lines.join('');
    }

    function paired(part) {
        // 只在同一整点内比较，不用最高气温配另一个时刻的最高湿度。
        if (!part.stats.temperature || !part.stats.apparent_temperature) return '';
        const gap = row => Math.abs(row.apparent_temperature - row.temperature);
        const r = part.rows.reduce((a, b) => gap(b) > gap(a) ? b : a);
        if (!gap(r)) return '';
        const extra = [];
        if (r.relative_humidity !== null) extra.push('湿度 ' + r.relative_humidity + '%');
        if (r.wind_speed_ms !== null) extra.push('风速 ' + r.wind_speed_ms + ' m/s');
        return clock(timestamp(r.time)) + ' 气温 ' + r.temperature + '°C，体感 ' +
            r.apparent_temperature + '°C' + (extra.length ? '，' + extra.join('，') : '') + '。';
    }

    function element(tag, text, cls) {
        const el = document.createElement(tag);
        if (text !== null) el.textContent = text;
        if (cls) el.className = cls;
        return el;
    }

    function table(rows, title) {
        const table = element('table', null, 'trip-table');
        table.append(element('caption', title));
        const labels = ['北京时间', ...names.map(k => FIELDS[k][0])];
        const heads = table.createTHead().insertRow();
        for (const heading of labels) {
            const th = element('th', heading);
            th.scope = 'col';
            heads.append(th);
        }
        const body = table.createTBody();
        for (const r of rows) {
            const tr = body.insertRow();
            const start = timestamp(r.time), end = timestamp(r.end);
            const time = element('th', null);
            time.scope = 'row';
            time.append(element('span', date(start)), element('span', clock(start) + '–' +
                (date(end) !== date(start) ? '次日 ' : '') + clock(end)));
            tr.append(time);
            for (const field of names) {
                const [label, unit] = FIELDS[field];
                const cell = element('td', show(r[field], unit), r[field] === null ? 'trip-unknown' : '');
                const head = element('span', label, 'trip-phone-title');
                head.setAttribute('aria-hidden', 'true');
                cell.prepend(head);
                tr.append(cell);
            }
        }
        return table;
    }

    function readings(rows, title, text) {
        const details = element('details', null, 'trip-readings');
        details.append(element('summary', text), table(rows, title));
        return details;
    }

    function leg(title, name, part, available) {
        const section = element('section', null, 'trip-panel trip-leg');
        section.append(element('h3', title + ' · ' + name));
        if (!part) {
            section.append(element('p', available ? '未选这段时间。' : '预报未核实，请另查当地天气。'));
            return section;
        }
        section.append(element('p', period(part.start, part.end), 'trip-time'));
        const list = element('dl', null, 'trip-metrics');
        for (const [field, label, maxOnly] of [
            ['apparent_temperature', '体感温度'],
            ['temperature', '气温'],
            ['relative_humidity', '相对湿度'],
            ['wind_speed_ms', '风速'],
            ['precipitation_mm', '小时降水量', true],
            ['precipitation_probability', '小时降水概率', true]
        ]) {
            const value = part.stats[field], unit = FIELDS[field][1];
            const prefix = maxOnly && part.rows.length > 1 ? '最' + (unit === '%' ? '高' : '大') : '';
            const line = element('div', null);
            line.append(element('dt', prefix + label));
            if (!value) line.append(element('dd', '有缺项', 'trip-unknown'));
            else {
                const lower = maxOnly || value.low === value.high ? '' : value.low + ' 至 ';
                line.append(element('dd', lower + show(value.high, unit)));
            }
            list.append(line);
        }
        section.append(list);
        const example = paired(part);
        if (example && part.rows.length > 1) section.append(element('p', example, 'trip-paired'));
        section.append(readings(part.rows, title + '的逐小时预报', '核对这段的逐小时数值'));
        return section;
    }

    function attach(root) {
        const field = name => root.querySelector('[data-trip="' + name + '"]');
        const from = field('from'), back = field('back'), button = field('load');
        const out = field('out'), home = field('home'), span = field('span');
        const status = field('status'), result = field('result'), pair = field('pair');
        const difference = field('difference'), all = field('all');
        const soon = field('soon'), tomorrow = field('tomorrow');
        const farm = root.dataset.mode === 'farm';
        const goal = field('goal');
        const backCode = () => farm ? from.value : (back.value || from.value);
        const points = new Map(Array.from(from.options).filter(o => o.value).map(o => [o.value, o.textContent]));
        const place = code => points.get(code);
        let packets = null, controller = null, timer = null, version = 0, choices = null;

        function clear(message) {
            version++;
            if (controller) controller.abort();
            controller = null;
            window.clearTimeout(timer);
            packets = null;
            button.disabled = !points.has(from.value);
            status.textContent = message;
            result.hidden = true;
            out.replaceChildren();
            home.replaceChildren();
            difference.textContent = '';
            pair.replaceChildren();
            all.replaceChildren();
        }

        function current() {
            if (!packets) return false;
            if (from.value !== packets.a || backCode() !== packets.b) {
                clear('地点已改，请重新查看。');
                return false;
            }
            const remaining = packets.remaining();
            if (!(remaining > 0)) {
                clear('这次预报已到复查时间，请重新获取。');
                return false;
            }
            window.clearTimeout(timer);
            timer = window.setTimeout(current, Math.ceil(remaining));
            return true;
        }

        function update(remember = false) {
            if (!current()) return;
            const {go, come, a, b} = packets;
            if (remember) choices = [out.value, home.value];
            const size = Number(span.value);
            if (farm) {
                const parts = farmPair(go, out.value, home.value, size);
                difference.textContent = farmSummary(parts, goal.value);
                pair.replaceChildren();
                if (parts) pair.append(leg('原定', place(a), parts.out, go), leg('备选', place(a), parts.home, go));
                return;
            }
            const parts = travel(go, come, out.value, home.value, size);
            if (!go || !come) {
                difference.textContent = (!go ? '出门' : '回家') + '这段没取到，无法比较。请另查当地预报。';
            } else {
                difference.textContent = compare(parts);
            }
            pair.replaceChildren();
            if (parts) {
                pair.append(leg('出门', place(a), parts.out, go), leg('回家', place(b), parts.home, come));
            }
        }

        function times(select, packet, preferred) {
            select.replaceChildren(new Option(packet ? (farm ? '请选择时间' : '不看这段') : '预报未核实', ''));
            select.disabled = !packet;
            if (!packet) return;
            let group;
            for (const row of packet.rows.slice(1, COUNT - Number(span.value) + 1)) {
                const start = timestamp(row.time);
                if (!group || group.label !== date(start)) {
                    group = element('optgroup', null);
                    group.label = date(start);
                    select.append(group);
                }
                group.append(new Option(at(start), row.time));
            }
            select.value = preferred;
            if (select.selectedIndex < 0) select.value = '';
        }

        function moveTo(target) {
            target.focus({preventScroll: true});
            target.scrollIntoView({block: 'start'});
        }

        function display() {
            const {a, b, go, come, valid, expires} = packets;
            const notes = [];
            if (!go) notes.push(place(a) + '预报未核实。');
            if (!come && a !== b) notes.push(place(b) + '预报未核实。');
            for (const p of valid) {
                const distance = p.offset < 0.01 ? '不到 0.01' : '约 ' + p.offset.toFixed(2);
                notes.push(place(p.reference) + ' ' + at(p.fetched) + ' 取回，格点距驻地' + distance + ' 公里。');
                all.append(readings(p.rows, place(p.reference) + ' · 首行含当前小时已过去的时间',
                    '展开' + place(p.reference) + '全部 48 小时预报'));
            }
            if (go && come && a !== b && go.grid === come.grid)
                notes.push('两处返回同一预报格点，请留意当地差异。');
            notes.push('北京时间 ' + at(expires) + ' 请重新查看。起报时间未知。');
            times(out, go, choices ? choices[0] : (go ? go.rows[1].time : ''));
            times(home, come, choices ? choices[1] : (!go && come ? come.rows[1].time : ''));
            if (choices && ((go && out.value !== choices[0]) || (come && home.value !== choices[1]))) {
                notes.push('有时间已超出预报范围，请重选。');
            }
            status.textContent = notes.join(' ');
            if (!farm) soon.disabled = !go;
            tomorrow.disabled = !go || !come;
            result.hidden = false;
            update();
            moveTo(status);
            current();
        }

        async function query(code, signal) {
            try {
                const response = await fetch(root.dataset.url + '?point=' + encodeURIComponent(code), {
                    cache: 'no-store', credentials: 'same-origin', redirect: 'error',
                    referrerPolicy: 'no-referrer', signal
                });
                if (!response.ok) return null;
                return received(await response.json(), code, response.headers.get('X-Trip-Served-At-Ms'));
            } catch (_) {
                return null;
            }
        }

        async function load() {
            const a = from.value, b = backCode();
            if (controller || !points.has(a) || !points.has(b)) return;
            clear('正在核对预报…');
            const id = version;
            const req = new AbortController();
            controller = req;
            button.disabled = true;
            const timeout = window.setTimeout(() => req.abort(), 15000);
            const codes = [...new Set([a, b])];
            try {
                const elapsed = elapsedClock(window);
                const data = await Promise.all(codes.map(code => query(code, req.signal)));
                if (id !== version) return;
                const batch = batchWindow(data, elapsed);
                if (req.signal.aborted || !batch) {
                    clear('没能核实小时预报。请稍后重试，或另查当地预报和正式预警。');
                    return;
                }
                const atPoint = code => batch.valid.find(p => p.reference === code);
                packets = {...batch, a, b, go: atPoint(a), come: atPoint(b)};
                button.textContent = '重新查看';
                display();
            } finally {
                window.clearTimeout(timeout);
                if (id === version) {
                    controller = null;
                    button.disabled = false;
                }
            }
        }

        // 跨页只保留当前第一个乡镇。不同于返程点、开工时间等留在本页的选择。
        function syncTownLinks() {
            const page = root.closest('.trip-page');
            if (!page) return;
            for (const link of page.querySelectorAll('.trip-intro a, .trip-switch a')) {
                const url = new URL(link.href);
                if (points.has(from.value)) url.searchParams.set('point', from.value);
                else url.searchParams.delete('point');
                link.href = url.href;
            }
        }
        if (farm) goal.addEventListener('change', () => update());
        for (const select of (farm ? [from] : [from, back])) {
            select.addEventListener('change', () => {
                choices = null;
                syncTownLinks();
                clear(points.has(from.value) ? '已选地点。请查小时预报。' :
                    (farm ? '请先选干活的乡镇。' : '请先选出发的乡镇。'));
            });
        }
        button.addEventListener('click', load);
        for (const select of [out, home]) select.addEventListener('change', () => update(true));
        span.addEventListener('change', () => {
            if (!current()) return;
            const prior = [out.value, home.value];
            times(out, packets.go, prior[0]);
            times(home, packets.come, prior[1]);
            update(true);
            if (out.value !== prior[0] || home.value !== prior[1]) {
                difference.textContent = '有时间已超出预报范围，请重选。' + difference.textContent;
            }
        });
        if (!farm) soon.addEventListener('click', () => {
            if (!current() || !packets.go) return;
            out.value = packets.go.rows[1].time;
            home.value = '';
            update(true);
            moveTo(difference);
        });
        tomorrow.addEventListener('click', () => {
            if (!current() || !packets.go || !packets.come) return;
            [out.value, home.value] = tomorrowPair(packets.go.start, farm);
            update(true);
            moveTo(difference);
        });
        document.addEventListener('visibilitychange', current);
        window.addEventListener('focus', current);
        window.addEventListener('pageshow', () => { syncTownLinks(); current(); });
        window.addEventListener('pagehide', () => {
            choices = null;
            clear('请重新查看小时预报。');
        });
        clear('');
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {read, timestamp, period, segment, travel, compare, paired, key, farmPair, farmSummary,
            elapsedClock, received, batchWindow, tomorrowPair};
    } else {
        document.querySelectorAll('[data-trip-root]').forEach(attach);
    }
}());

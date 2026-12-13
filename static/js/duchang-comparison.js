/* 都昌历史图层。计算与展示分开，页面、无网复核和单测使用同一份函数。 */
(function (host) {
    'use strict';
    const rate = 'hvi_intensity_score';
    const size = 'risk_burden_score';
    const road = 'route_distance_km';
    const defaults = Object.freeze({
        method: 'fixed', days: 'all', start: 'center', radius: '200', water: 'strict', access: 'apart'
    });
    const allowed = {
        method: ['fixed', 'equal', 'fixed_geo', 'ranked', 'historical', 'no_surface'],
        days: ['all', 'paired'], start: ['center', 'settlements'],
        radius: ['100', '200', '250', '500'], water: ['strict', 'short', 'medium', 'all'],
        access: ['apart', 'filter', 'combine']
    };
    const round = n => Math.round(n * 1e8) / 1e8;
    const number = x => Number.isFinite(x) && x >= 0;
    const valid01 = x => number(x) && x <= 1;
    const pick = (v, key) => allowed[key].includes(v) ? v : defaults[key];
    function options(raw = {}) {
        const q = Object.fromEntries(Object.keys(defaults).map(k => [k, pick(raw[k], k)]));
        // 排位对照固定使用原始采样口径，避免将配对日温度混进旧分数。
        if (['ranked', 'historical'].includes(q.method)) q.days = 'all';
        return q;
    }
    function estimate(cell, q) {
        const missing = {distance: null, count: 0, total: 0, reason: '路程资料未核实'};
        if (!cell || cell.status !== 'eligible') return missing;
        const group = q.start === 'center' ? [cell.center] : cell.settlements;
        if (!Array.isArray(group) || !group.length) return {...missing, reason: '格内缺少可用的公开聚落点'};
        const candidates = [];
        let reason = '缺少同院往返路程';
        for (const point of group) {
            if (!point || !number(point.offset_m)) continue;
            if (point.access !== 'clear') {
                reason = '接入线涉水或水域资料缺失';
                continue;
            }
            if (point.offset_m > Number(q.radius)) {
                reason = '起点距路网约 ' + point.offset_m + ' 米，超出接入范围';
                continue;
            }
            const entry = point.routes?.[q.water];
            if (!entry) {
                reason = point.outbound_only?.includes(q.water) ? '只核得去程，缺同院返程' : '未找到同院往返，路况待核';
                continue;
            }
            const {out_m: out, back_m: back, max_wet_m: wet, facility_offset_m: end} = entry;
            if (![out, back, wet, end].every(number) || end > 200 ||
                (q.water === 'strict' && wet > 0) || (q.water === 'short' && wet >= 30) ||
                (q.water === 'medium' && wet > 100)) continue;
            candidates.push({out, back, wet, end, begin: point.offset_m, km: (out + back) / 1000});
        }
        if (!candidates.length) return {...missing, total: group.length, reason: group.length > 1 ? '各起点均需补查接入或往返' : reason};
        candidates.sort((a, b) => a.km - b.km);
        // 多个公开聚落用中位数着色，保留极差和有效点数，不能挑最近的那个替代全格。
        const j = Math.floor(candidates.length / 2);
        return {distance: .5 * (candidates[j].km + candidates[candidates.length - j - 1].km),
            count: candidates.length, total: group.length, candidates,
            min: candidates[0].km, max: candidates[candidates.length - 1].km};
    }
    function scores(row, q, route) {
        const blank = {a: null, b: null};
        if (!row || !['eligible', 'no_population', 'water_review'].includes(row.comparison_status))
            throw new Error('网格状态不明');
        if (row.comparison_status !== 'eligible') return blank;
        const ranks = row.rank_reference;
        if (!Array.isArray(ranks) || ranks.length !== 4 ||
            !ranks.every(n => Number.isInteger(n) && n >= 2 && n <= 3212))
            throw new Error('排名参照缺项');
        if (!number(row.age65_share_pct) || row.age65_share_pct > 100 || !valid01(row.share01) ||
            !valid01(row.paired_heat01) || !valid01(row.heat01) ||
            !valid01(row.surface01) || !valid01(row.amount01) ||
            row.positive_population_support !== true || !number(row.permanent_water_pct) ||
            row.permanent_water_pct >= 50) throw new Error('输入未通过核验');
        const share = Math.max(0, Math.min(1, (row.age65_share_pct - 5) / 21));
        if (Math.abs(share - row.share01) > 5.1e-11) throw new Error('占比与参照刻度不一致');
        const ranked = ['ranked', 'historical'].includes(q.method);
        const [h, v, a, b] = ranked
            ? row.rank_reference.map(n => n / 3212)
            : [q.days === 'paired' ? row.paired_heat01 : row.heat01, row.surface01, share, row.amount01];
        if (![h, v, a, b].every(valid01)) throw new Error('模型输入超出范围');
        const combine = p => {
            let s = .4 * h + .2 * v + .4 * p;
            if (q.method === 'equal') s = (h + v + p) / 3;
            if (q.method === 'no_surface') s = (h + p) / 2;
            if (['fixed_geo', 'historical'].includes(q.method)) s = Math.cbrt(h * v * p);
            if (q.access === 'filter' && !number(route?.distance)) return null;
            if (q.access === 'combine') {
                if (!number(route?.distance)) return null;
                // 仅用于并排看变化。总路程超过 40 km 后该分项不再加分。
                s = .8 * s + .2 * Math.min(1, route.distance / 40);
            }
            return round(100 * s);
        };
        return {a: combine(a), b: combine(b), h, v, pShare: a, pAmount: b};
    }
    function compute(rows, routes, raw) {
        const q = options(raw);
        const results = new Map();
        let nRoute = 0;
        for (const row of rows) {
            const id = row.cell_id;
            if (typeof id !== 'string' || !/^h28v06-r[0-9]{4}-c[0-9]{4}$/.test(id) || results.has(id))
                throw new Error('网格编号无效或重复');
            const route = estimate(row.comparison_status === 'eligible' ? routes?.cells?.[id] : null, q);
            if (number(route.distance)) nRoute++;
            results.set(id, {id, route, ...scores(row, q, route)});
        }
        const keep = [...results.values()].filter(x => number(x.a) && number(x.b));
        const top = key => {
            const copy = keep.slice().sort((x, y) => y[key] - x[key] || (x.id < y.id ? -1 : x.id > y.id ? 1 : 0));
            copy.forEach((row, index) => { row[key + 'Rank'] = index + 1; });
            return copy.slice(0, 100).map(x => x.id);
        };
        const left = top('a');
        const right = new Set(top('b'));
        return {results, n: keep.length, nRoute, q, common: left.filter(id => right.has(id)).length};
    }
    function describe(x) {
        const dist = km => km < .1 ? (1000 * km).toFixed(1) + ' 米' : km.toFixed(2) + ' 公里';
        if (!number(x.distance)) return x.reason;
        if (x.count > 1) {
            return x.count + '/' + x.total + ' 个聚落能估算。往返 ' + dist(x.min) + ' 至 ' + dist(x.max) +
                '，中位 ' + dist(x.distance) + '。' + (x.candidates.some(r => r.wet > 0) ? '含待核涉水段。' : '');
        }
        const r = x.candidates[0];
        const prefix = x.total > 1 ? '仅 1/' + x.total + ' 个点有结果。' : '';
        const via = '两端距路网约 ' + r.begin + ' 米和 ' + r.end + ' 米。';
        if (!x.distance) return prefix + '两端接入点重合，仍需核实接入。' + via;
        return prefix + '同院往返 ' + dist(x.distance) + '。去 ' + dist(r.out / 1000) + '，回 ' +
            dist(r.back / 1000) + '。' + via + (r.wet > 0 ? '最长连续待核涉水约 ' + r.wet.toFixed(1) + ' 米。' : '');
    }
    async function fetchVerified(ref, acceptBytes) {
        if (!ref?.url || !ref.hash || !host.crypto?.subtle) throw new Error('无法核对地图版本');
        const target = new URL(ref.url, host.location.href);
        if (target.origin !== host.location.origin || !['http:', 'https:'].includes(target.protocol))
            throw new Error('地图来源不符');
        const r = await fetch(target, {credentials: 'same-origin', redirect: 'error'});
        if (!r.ok) throw new Error('地图资料未返回');
        const bytes = await r.arrayBuffer();
        const digest = await host.crypto.subtle.digest('SHA-256', bytes);
        const hash = Array.from(new Uint8Array(digest), v => v.toString(16).padStart(2, '0')).join('');
        if (hash !== ref.hash) throw new Error('地图资料与当前页面版本不一致');
        const data = JSON.parse(new TextDecoder().decode(bytes));
        // 只向下载控件交付已核过摘要且可解析的同一份字节，避免二次请求拿到不同版本。
        if (acceptBytes) acceptBytes(bytes);
        return data;
    }

    // 两种显示几何都按西北、东北、东南、西南顺序保存。依照点击经纬度反查，
    // 避免 Canvas 将约 1 km 的小格轮廓取整到像素后误选邻格。北西边界归本格。
    function indexAt(features, position) {
        if (!Number.isFinite(position?.lng) || !Number.isFinite(position?.lat)) return -1;
        const {lng, lat} = position;
        for (let i = 0; i < features.length; i++) {
            const ring = features[i].geometry.coordinates[0];
            if (lat > ring[0][1] || lat <= ring[2][1]) continue;
            const t = (ring[0][1] - lat) / (ring[0][1] - ring[2][1]);
            const west = ring[0][0] + t * (ring[3][0] - ring[0][0]);
            const east = ring[1][0] + t * (ring[2][0] - ring[1][0]);
            if (lng >= west && lng < east) return i;
        }
        return -1;
    }

    const dataset = {options, defaults, estimate, scores, compute, describe, fetchVerified, indexAt};
    if (typeof module !== 'undefined' && module.exports) module.exports = dataset;
    if (host) host.DuchangComparison = dataset;
})(typeof window === 'undefined' ? null : window);

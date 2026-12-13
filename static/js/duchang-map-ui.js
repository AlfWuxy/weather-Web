/* 历史地图的对照逻辑。仅使用按版本校验的公开格网。 */
(function () {
    'use strict';
    const root = document.getElementById('dcConfig');
    if (!root) return;
    const config = JSON.parse(root.textContent);
    const $ = name => document.getElementById(name);
    const model = window.DuchangComparison;
    const rate = 'hvi_intensity_score';
    const size = 'risk_burden_score';
    const road = 'route_distance_km';
    const teal = ['#f2f7f5', '#d1e8e2', '#95cdc2', '#57ada2', '#227974', '#10494e'];
    const purple = ['#f5f4fb', '#d9ddef', '#bfc2e0', '#8a8bbc', '#5c6498', '#2c3769'];
    const panel = $('dcScenario');
    const selector = key => $('dc-' + key);
    const api = {};
    let fusion = null;
    let routes = null;
    let run = null;
    function warn(message) {
        const node = $('dcFailure');
        if (node) {
            node.hidden = false;
            node.textContent = message;
        }
    }
    api.load = async url => {
        const results = await Promise.allSettled([
            model.fetchVerified({url, hash: config.base}),
            ...(config.fusion ? [model.fetchVerified(config.fusion)] : []),
            ...(config.routes ? [model.fetchVerified(config.routes)] : [])
        ]);
        if (results[0].status !== 'fulfilled') throw results[0].reason;
        const base = results[0].value;
        if (!panel || !config.fusion) return base;
        fusion = results[1].value;
        routes = results[2]?.value || null;
        if (!fusion || fusion.schema_version !== '2.0.0') {
            warn('融合资料未通过校验，暂时只显示原始图层。');
            fusion = null;
            return base;
        }
        if (!routes || routes.schema !== 'duchang-route-evidence/v1') {
            routes = null;
            warn('未取得核验过的往返资料。两张人口图和气温资料仍可比较。');
        }
        return base;
    };

    function breaks(state, key, template) {
        const sorted = state.cells.map(f => f.properties[key]).filter(Number.isFinite).sort((a, b) => a - b);
        const points = Array.from({length: 7}, (_, i) => sorted[Math.round(i * (sorted.length - 1) / 6)]);
        state.sortedValues.set(key, sorted);
        state.metadata.layers[key] = {...template, breaks: points, valid_cells: sorted.length,
            missing_cells: state.cells.length - sorted.length, min: points[0], median: points[3], max: points[6]};
    }
    function spec(label, definition, unit, palette, source) {
        return {label, short_label: label, definition, unit, palette, source, digits: 1};
    }

    function refresh(state, raw) {
        const q = model.options(raw);
        if (!routes) q.access = 'apart';
        Object.keys(q).forEach(key => { selector(key).value = q[key]; });
        selector('days').disabled = ['ranked', 'historical'].includes(q.method);
        run = model.compute(fusion.cells, routes, q);
        for (const f of state.cells) {
            const p = f.properties;
            const result = run.results.get(p.cell_id);
            if (!result) throw new Error('缺少原生网格');
            p[rate] = result.a;
            p[size] = result.b;
            p[road] = result.route.distance;
        }
        const method = selector('method').selectedOptions[0].textContent;
        for (const name of [rate, size]) {
            const original = config.layers[name];
            breaks(state, name, {...original, definition: original.definition + ' ' + method +
                (q.access === 'combine' ? '，在可算路程的格内，往返距离占 20%。' :
                    q.access === 'filter' ? '，只筛选有路程的格，分数不变。' : '，路程不计入。')});
        }
        if (routes) breaks(state, road, spec('同一卫生院往返', '到同一家卫生院再返回的路上距离，不含两端接入。', '公里', teal, '有向道路 · 车行'));
        const count = Math.min(100, run.n);
        $('dcSummary').textContent = run.n.toLocaleString('zh-CN') + ' 格可比 · 两图各取前 ' + count + '，重合 ' +
            run.common + ' 格' + (routes ? ' · 可估往返 ' + run.nRoute + ' 格' : '');
        $('dcHint').textContent = q.access === 'combine' ? '仅在可算路程的格内比较，路程占 20%，往返 40 公里封顶。' :
            q.access === 'filter' ? '仅保留有往返资料的格，分数不变。可对照候选范围改变对排名的影响。' :
            q.water !== 'strict' ? '保留的涉水段仍需现场核实。' :
            selector('days').disabled ? '排名参照固定为分开取样。' : '切换路程假设不会改变人口图名次。';
    }

    api.install = (state, fields, setLayer, select) => {
        if (!fusion || !panel) return;
        const params = new URLSearchParams(location.search);
        const rows = new Map(fusion.cells.map(r => [r.cell_id, r]));
        const extras = ['night_lst_c', 'age65_amount_band', 'lst_water_adjusted_c', 'nearest_facility_drive_min', 'e2sfca_score'];
        for (const f of state.cells) {
            const p = f.properties;
            const row = rows.get(p.cell_id);
            for (const key of extras) p[key] = row[key] ?? null;
            p.age65_amount_band = Number.isFinite(row.amount01) ? Math.round(20 * row.amount01) : null;
        }
        const additions = [rate, size];
        if (routes) additions.push(road);
        fields.unshift(...additions);
        fields.push(...extras);
        Object.assign(state.metadata.layers, config.layers);
        breaks(state, 'night_lst_c', spec('夜间地表温度', '夏季晴空夜间平均地表温度，不能当作气温。', '°C', purple, 'MYD11A1 · 夜间'));
        breaks(state, 'age65_amount_band', spec('老年人口量档', '模型估计量按对数分档。零档包括非常小的量。', '档', teal, 'ASPECT 2020'));
        const query = Object.fromEntries(Object.keys(model.defaults).map(k => [k, params.get('dc_' + k)]));
        refresh(state, query);
        if (!routes) panel.querySelectorAll('[data-route]').forEach(el => { el.disabled = true; });
        const current = () => Object.fromEntries(Object.keys(model.defaults).map(k => [k, selector(k).value]));
        const repaint = key => {
            refresh(state, current());
            setLayer([rate, size, road].includes(key) ? key : rate);
        };
        Object.keys(model.defaults).forEach(k => selector(k).addEventListener('change', () => {
            const direct = ['start', 'radius', 'water'].includes(k) && selector('access').value === 'apart';
            repaint(direct ? road : k === 'access' && state.activeLayer === road ? rate : state.activeLayer);
        }));
        panel.querySelectorAll('[data-view]').forEach(b => b.addEventListener('click', () => setLayer(b.dataset.view)));
        const examples = {
            coast: ['h28v06-r0099-c0198', rate, {}, '此格水面占 99.60%，两张主图均待核。'],
            population: ['h28v06-r0083-c0160', size, {}, '这格只在估计量图进入前百。切换两图查看名次。'],
            crossing: ['h28v06-r0102-c0196', road, {water: 'short'}, '切回“全部排除”核对里程变化，桥涵仍待查。'],
            village: ['h28v06-r0056-c0135', road, {start: 'settlements'}, '切回“网格中心”，再看哪种起点可以估算。']
        };
        panel.querySelectorAll('[data-case]').forEach(b => b.addEventListener('click', () => {
            const example = examples[b.dataset.case];
            refresh(state, example ? example[2] : {});
            setLayer(example ? example[1] : rate);
            if (example) {
                select(state.cellById.get(example[0]), {zoom: true});
                $('dcHint').textContent = example[3];
            } else {
                $('gisResetView').click();
            }
        }));
        state.activeLayer = rate;
        state.referenceRows = rows;
        panel.hidden = false;
    };

    api.markerToggle = state => {
        if (!fusion || !state.map) return;
        const toggle = $('gisToggleFacilities');
        if (!toggle) return;
        const list = window.L.layerGroup(config.markers.map(p => {
            const label = document.createElement('span');
            label.textContent = p.name + ' · 示意点，开放与接诊情况待核';
            return window.L.circleMarker([p.lat, p.lon], {radius: 6, fillOpacity: 1, fillColor: '#142e56',
                color: '#fff', weight: 2}).bindTooltip(label).bindPopup(label.cloneNode(true));
        }));
        const apply = () => toggle.checked ? list.addTo(state.map) : list.remove();
        toggle.addEventListener('change', apply);
        apply();
    };
    api.query = url => {
        if (!run) return;
        for (const [k, v] of Object.entries(run.q)) {
            if (v !== model.defaults[k]) url.searchParams.set('dc_' + k, v);
            else url.searchParams.delete('dc_' + k);
        }
    };
    api.inspect = (state, p) => {
        if (!run) return;
        const box = $('dcDetails');
        const row = state.referenceRows.get(p.cell_id);
        const x = run.results.get(p.cell_id);
        panel.querySelectorAll('[data-view]').forEach(b => b.setAttribute('aria-pressed', String(state.activeLayer === b.dataset.view)));
        box.hidden = false;
        box.replaceChildren();
        function line(text, tag = 'p') {
            const item = document.createElement(tag);
            item.textContent = text;
            box.append(item);
            return item;
        }
        if (row.comparison_status !== 'eligible') {
            const reason = row.comparison_status === 'water_review' ?
                '水面占 ' + p.permanent_water_pct.toFixed(2) + '%，居住位置待核。' : '缺少正人口模型支持，不能推断这里没有居民。';
            line('两张图均暂缓比较', 'strong');
            line(reason);
            return;
        }
        const reading = (v, rank) => Number.isFinite(v) ? v.toFixed(1) + ' 分 · 第 ' + rank + ' 格' : '缺往返资料，暂缓';
        line('占比图　' + reading(x.a, x.aRank), 'strong');
        line('量　图　' + reading(x.b, x.bRank), 'strong');
        line('65 岁及以上约占 ' + p.age65_share_pct.toFixed(2) + '%，估计量第 ' +
            Math.round(20 * row.amount01) + ' 档（0–20）。');
        line('热环境 ' + x.h.toFixed(2) + ' · 地表 ' + x.v.toFixed(2) +
            ' · 人口 ' + x.pShare.toFixed(2) + ' / ' + x.pAmount.toFixed(2));
        const paired = run.q.days === 'paired';
        line('昼 / 夜地表 ' + (paired ? row.paired_day_c : p.q3_lst_c_mean).toFixed(1) + ' / ' +
            (paired ? row.paired_night_c : row.night_lst_c).toFixed(1) + ' °C · ' +
            (paired ? '配对 ' + row.paired_dates : '各 ' + p.q3_dates + ' / ' + row.night_dates) + ' 天');
        if (p.permanent_water_pct >= 20) line('水面占比较高，地表读数可能受水面影响。');
        if (routes) {
            line((run.q.start === 'center' ? '格心' : '公开聚落') + ' · ' + selector('water').selectedOptions[0].textContent, 'strong');
            line(model.describe(x.route));
        }
    };
    window.DuchangMapUI = api;
})();

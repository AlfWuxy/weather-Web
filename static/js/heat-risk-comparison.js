(function () {
    'use strict';

    // 三个文件都须为已审版本。即使对照包缺失，原工作台仍独立运行。
    const SHA = {
        grid: 'c72b6d1a9ac9ba2c53bdf3ffdc1aadb14775c15ced2e156674e64be3a8a40237',
        workbench: '40d9d073b87e8f711f062ce9d2ad6ec3d748c8fe51cda1761ae266838909400b',
        comparison: '40097cc0119b2dce2e5738042a41ad3d1708afcfa18b2909fe6ca0abcf4ec42e'
    };
    const N = 1606;
    const PERIOD = ['day', 'night', 'both', 'paired'];
    const CONTEXT = ['surface', 'reference'];
    const BUDGET = ['50', '100', '200'];
    const GROUPS = [
        {label: '均未入选', color: '#e0dfd5'},
        {label: '仅占比入选', color: '#007b71'},
        {label: '仅估计量入选', color: '#d4750b'},
        {label: '共同入选', color: '#562a7a'}
    ];
    const WEIGHT = {I: '始终入选', O: '始终未入选', V: '随权重变化', '?': '稳定性未定'};

    async function verified(bytes, key) {
        if (!window.crypto?.subtle) return false;
        try {
            const digest = await window.crypto.subtle.digest('SHA-256', bytes);
            return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('') === SHA[key];
        } catch (_) {
            return false;
        }
    }

    function validate(data, cells) {
        const scored = cells.filter((c) => c.scored);
        if (data.schema !== 'duchang.heat-comparison.2' || data.sources_sha256?.grid !== SHA.grid ||
            data.sources_sha256?.workbench !== SHA.workbench || scored.length !== N ||
            data.rows?.length !== N || data.rows.some(([id], i) => id !== scored[i].id)) {
            throw new Error('对照网格不一致');
        }
        if (data.paired_rank2?.length !== N || data.rows.some((row, i) => {
            const [, , , nightCount, n, daySum, nightSum] = row;
            return row.length !== 7 || !Number.isInteger(n) || n < 1 ||
                n > Math.min(nightCount, scored[i].p.q3_dates) ||
                ![daySum, nightSum].every((v) => Number.isInteger(v) && v >= n*7500 && v <= n*65535);
        })) throw new Error('共同日期样本不完整');
        for (const period of PERIOD) for (const context of CONTEXT) for (const aim of ['share', 'amount']) {
            const model = data.models[period + '.' + context + '.' + aim];
            if (model.position.length !== N || new Set(model.position).size !== N ||
                model.position.some((v) => !Number.isInteger(v) || v < 1 || v > N) ||
                BUDGET.some((k) => model.weight_check[k].length !== N || /[^IOV?]/.test(model.weight_check[k]))) {
                throw new Error('排名列或权重检查列有误');
            }
        }
        return new Map(scored.map((cell, i) => [cell.id, i]));
    }

    // 夜间层只存原值和有效次数。详情需要的百分位与构建器同样采用并列平均秩。
    function nightRanks(rows) {
        const sorted = rows.map((row) => row[2]).sort((a, b) => a-b);
        const rank = new Map();
        let start = 0;
        while (start < sorted.length) {
            let end = start + 1;
            while (end < sorted.length && sorted[start] === sorted[end]) end++;
            rank.set(sorted[start], start + 1 + end);
            start = end;
        }
        return rows.map((row) => rank.get(row[2]));
    }

    function create({app, cells, node, townName, choose, changed, params}) {
        const get = (id) => document.getElementById('hrwCmp' + id);
        const period = get('Period');
        const context = get('Context');
        const budget = get('Budget');
        const ok = new Set();
        let data, index, night, loading = false;
        let share, amount, sets;
        let k = 100;
        const validOr = (name, values, fallback) => values.includes(params.get(name)) ? params.get(name) : fallback;
        period.value = validOr('period', PERIOD, 'both');
        context.value = validOr('context', CONTEXT, 'surface');
        budget.value = validOr('k', BUDGET, '100');

        async function readBase(response, key) {
            if (!window.crypto?.subtle || typeof response.arrayBuffer !== 'function' ||
                typeof TextDecoder === 'undefined' || typeof AbortController === 'undefined') return response.json();
            const bytes = await response.arrayBuffer();
            if (await verified(bytes, key)) {
            ok.add(key);
        } else {
            // 传输过程中只增减 JSON 外部空白时，可保留原图。对照层仍要求原始字节全部一致。
            const view = new Uint8Array(bytes);
            const space = (c) => c === 32 || c === 9 || c === 10 || c === 13;
            let start = 0, end = view.length;
            while (start < end && space(view[start])) start += 1;
            while (start < end && space(view[end - 1])) end -= 1;
            if ((start === 0 && end === view.length) || !await verified(view.subarray(start, end), key)) {
                throw new Error('网格或分值版本不同，暂停使用该批资料');
            }
        }
            return JSON.parse(new TextDecoder().decode(bytes));
        }

        function report(message, retry = false) {
            get('Status').textContent = message;
            get('Status').hidden = !message;
            get('Retry').hidden = !retry;
            get('Result').hidden = !!message;
        }

        async function open() {
            if (data || loading) return;
            if (!ok.has('grid') || !ok.has('workbench')) {
                report('无法核实底图和原版分数。请在安全连接下重新加载已核验的版本。');
                return;
            }
            loading = true;
            report('正在核验图层版本…');
            const controller = new AbortController();
            const timer = window.setTimeout(() => controller.abort(), 12000);
            try {
                const response = await fetch(app.dataset.comparisonUrl, {
                    headers: {Accept: 'application/json'}, signal: controller.signal
                });
                if (!response.ok) throw new Error('对照包未返回');
                const bytes = await response.arrayBuffer();
                if (!(await verified(bytes, 'comparison'))) throw new Error('对照包摘要不同');
                const result = JSON.parse(new TextDecoder().decode(bytes));
                index = validate(result, cells());
                night = nightRanks(result.rows);
                data = result;
                report('');
                refresh();
            } catch (_) {
                data = null;
                index = null;
                report('对照资料未取得或版本不符，已暂停排名。可重试或返回逐日工作台。', true);
                changed();
            } finally {
                window.clearTimeout(timer);
                loading = false;
            }
        }

        function group(j) {
            return Number(share.position[j] <= k) + 2 * Number(amount.position[j] <= k);
        }

        function groupFor(cell) {
            const j = index?.get(cell?.id);
            return j === undefined ? null : GROUPS[group(j)];
        }

        function tooltip(cell) {
            const j = index?.get(cell?.id);
            if (j === undefined) return '暂无可核验的排名';
            return GROUPS[group(j)].label + ' · 占比第 ' + share.position[j] + '、估计量第 ' + amount.position[j];
        }

        function refresh() {
            if (!data) return;
            k = Number(budget.value);
            const prefix = period.value + '.' + context.value + '.';
            share = data.models[prefix + 'share'];
            amount = data.models[prefix + 'amount'];
            sets = [[], [], [], []];
            data.rows.forEach((_, i) => sets[group(i)].push(i));
            const overlap = sets[3].length;
            get('Shared').textContent = overlap + ' / ' + k + ' 格';
            get('Explanation').textContent = '各取前 ' + k + ' 格，重合 ' + overlap + ' 格，两边各有 ' + (k - overlap) + ' 格不同。';
            const original = period.value === 'day' && context.value === 'reference';
            get('Preset').textContent = original ? '改看昼夜并去掉距离' : '用原版条件对照';
            get('ContextHint').textContent = context.value === 'reference'
                ? '含距参考点的直线距离。参考点多为乡镇驻地，不能当成到院路程。'
                : '只看树木覆盖缺口与建成区。通行条件需另查。';
            const sampling = get('Sampling');
            sampling.hidden = !['both', 'paired'].includes(period.value);
            if (!sampling.hidden) {
                const switched = (aim) => {
                    const full = data.models['both.' + context.value + '.' + aim].position;
                    const paired = data.models['paired.' + context.value + '.' + aim].position;
                    return full.filter((p, j) => p <= k && paired[j] > k).length;
                };
                sampling.textContent = '改用两次都拍到的日期，每格可用 16–66 对。与各自采样相比，' +
                    '占比名单换了 ' + switched('share') + ' 格，估计量名单换了 ' + switched('amount') + ' 格。';
            }
            const options = [3, 1, 2, 0].map((g) => {
                const set = sets[g];
                // 审阅各组时按组内较靠前的名次浏览，所有入选和未入选格都有键盘入口。
                const key = (i) => g === 3 ? Math.max(share.position[i], amount.position[i])
                    : Math.min(share.position[i], amount.position[i]);
                set.sort((a, b) => key(a) - key(b) || a-b);
                const button = node('button', 'hrw-compare-group');
                button.type = 'button';
                button.dataset.group = String(g);
                const marker = node('i');
                marker.style.backgroundColor = GROUPS[g].color;
                button.append(marker, node('span', null, GROUPS[g].label), node('strong', null, set.length + ' 格'));
                let cursor = 0;
                button.disabled = !set.length;
                button.addEventListener('click', () => {
                    choose(data.rows[set[cursor]][0]);
                    cursor = (cursor+1) % set.length;
                });
                return button;
            });
            get('Groups').replaceChildren(...options);
            const certain = (model) => Array.from(model.weight_check[k]).filter((v) => v === 'I').length;
            get('Robust').replaceChildren(
                node('strong', null, '权重改变后仍能入选'),
                node('p', null, '占比名单 ' + certain(share) + ' 格，估计量名单 ' + certain(amount) + ' 格。'),
                node('p', 'hrw-compare-caption', '每项权重在 20% 至 50% 之间。仅检验名次，不代表预测准确率。')
            );
            changed();
        }

        function details(cell, reason) {
            get('Town').textContent = cell ? townName(cell) : '选择网格';
            get('Cell').textContent = cell ? cell.id + (cell.townshipMethod === 'nearest_seat' ? ' · 乡镇近似归属' : '') : '';
            const evidence = get('Evidence');
            const j = index?.get(cell?.id);
            if (j === undefined) {
                const text = reason || (!cell ? '未匹配到网格，无法比较。' : '暂无可核验的对照排名。');
                get('Peek').textContent = text;
                evidence.replaceChildren(node('p', null, text), node('p', 'hrw-compare-caption', '缺少排名不能说明此处无人居住或没有需求。'));
                return;
            }
            get('Peek').textContent = tooltip(cell);
            const [, amount2, temp, count, common, daySum, nightSum] = data.rows[j];
            const paired = period.value === 'paired';
            const pct = (u) => (u / (2*N)).toFixed(3);
            const restore = (percent) => Math.round(percent * (2*N) / 100);
            const value = (v) => Number(v.toFixed(2)).toString();
            const gridCard = (label, model, col, text) => {
                const card = node('div', 'hrw-compare-rank');
                const line = node('div');
                line.append(node('strong', null, label), node('span', null, '第 ' + model.position[j] + ' 名'));
                card.append(line, node('p', null, text + ' · 人口项 ' + pct(col)),
                    node('p', 'hrw-compare-caption', '改变权重时' + WEIGHT[model.weight_check[k][j]]));
                return card;
            };
            const head = node('h3', 'hrw-compare-outcome', GROUPS[group(j)].label);
            const age = gridCard('占比口径', share, restore(cell.exposure_pct),
                '65 岁及以上占 ' + value(cell.p.age65_share_pct) + '%');
            const mass = gridCard('估计量口径', amount, amount2, '65 岁及以上估计量');
            const h = period.value === 'day' ? restore(cell.hazard_pct) : period.value === 'night' ? night[j] :
                paired ? data.paired_rank2[j] : data.both_rank2[j];
            const v = context.value === 'surface' ? data.surface_rank2[j] : restore(cell.vulnerability_pct);
            const parts = node('dl', 'hrw-compare-facts');
            const fact = (key, val) => parts.append(node('dt', null, key), node('dd', null, val));
            fact('热环境相对位置', pct(h));
            fact('环境条件相对位置', pct(v));
            if (paired) {
                const pairedTemp = (total) => value(total / common * .02 - 273.15) + ' °C';
                fact('午后地表', pairedTemp(daySum));
                fact('次日凌晨地表', pairedTemp(nightSum));
                fact('配对样本', common + ' 对 · 两次均合格');
            } else {
                fact('白天地表', value(cell.p.q3_lst_c_mean) + ' °C · ' + cell.p.q3_dates + ' 天');
                fact('夜间地表', value(temp) + ' °C · ' + count + ' 天');
                fact('两次均合格', common + ' 对');
            }
            fact('树木覆盖', value(cell.p.tree_cover_pct) + '%');
            fact('建成区', value(cell.p.built_up_pct) + '%');
            const wet = cell.p.permanent_water_pct;
            fact('永久水域', String(wet) + '%');
            if (context.value === 'reference') fact('参考点直线距离', cell.facility_km + ' km');
            evidence.replaceChildren(head, age, mass, parts);
            if (paired || period.value === 'both') {
                const alternate = (paired ? 'both' : 'paired') + '.' + context.value + '.';
                const rank = (aim) => data.models[alternate + aim].position[j];
                evidence.appendChild(node('p', 'hrw-compare-caption',
                    (paired ? '各自采样时' : '只看配对时') + '，该格在占比名单排第 ' +
                    rank('share') + '，在估计量名单排第 ' + rank('amount') + '。'));
            }
            if (wet >= 20) {
                evidence.appendChild(node('p', 'hrw-compare-water', '水陆混合格。请核实陆地和聚落位置，未给温度另加固定修正值。'));
            }
            evidence.appendChild(node('p', 'hrw-compare-caption',
                '名次按三项等权合成，单项数值是 0 到 1 的相对位置，越大越靠前。卫星看的是地表，无法给出此处今天的气温。'));
        }

        function setParams(search, active) {
            for (const [key, select] of [['period', period], ['context', context], ['k', budget]]) {
                if (active) search.set(key, select.value);
                else search.delete(key);
            }
        }

        for (const select of [period, context, budget]) select.addEventListener('change', refresh);
        get('Retry').addEventListener('click', open);
        get('Preset').addEventListener('click', () => {
            const original = period.value === 'day' && context.value === 'reference';
            period.value = original ? 'both' : 'day';
            context.value = original ? 'surface' : 'reference';
            refresh();
        });
        return {open, readBase, details, groupFor, tooltip, setParams,
            legend: () => data ? GROUPS.slice().reverse() : [],
            title: () => data ? '人口对照 · 各前 ' + k + ' 格' : '历史排名暂不可用'};
    }

    window.DuchangComparison = {create};
})();

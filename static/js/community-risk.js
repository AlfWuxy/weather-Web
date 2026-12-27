(() => {
    'use strict';

    function validGrade(grade, level) {
        return grade?.level === level && typeof grade.name === 'string' && grade.name.trim()
            && typeof grade.description === 'string' && grade.description.trim()
            && typeof grade.color === 'string' && /^#[\da-f]{6}$/i.test(grade.color);
    }

    function readPageConfig() {
        const node = document.getElementById('community-risk-config');
        if (!node) return null;
        const text = node.textContent;
        node.textContent = '';
        node.remove();
        if (node.type !== 'application/json') return null;
        try {
            // 只保留可撤回的 Map，首屏坐标条目和 JSON 原文均不进入页面状态。
            const {coordinateEntries, heatLevels, loginPath} = JSON.parse(text);
            if (typeof loginPath !== 'string' || !loginPath.startsWith('/')) return null;
            const login = new URL(loginPath, window.location.href);
            if (login.origin !== window.location.origin || login.pathname !== loginPath) return null;
            if (!Array.isArray(heatLevels) || heatLevels.length !== 5 || !heatLevels.every(validGrade)) return null;
            if (!Array.isArray(coordinateEntries)) return null;
            const communityCoords = new Map();
            for (const entry of coordinateEntries) {
                if (!Array.isArray(entry) || entry.length !== 2 || typeof entry[0] !== 'string'
                    || communityCoords.has(entry[0])) return null;
                communityCoords.set(entry[0], coordinatePair(entry[1]));
            }
            return {communityCoords, heatLevels, loginPath};
        } catch {
            return null;
        }
    }

    const {communityCoords, heatLevels, loginPath} = readPageConfig() || {};
    const riskNotice = document.getElementById('weatherUnavailableAlert');
    const diseaseFilter = document.getElementById('diseaseFilter');
    const layerSelect = document.getElementById('layerSelect');

    let riskMap = null;
    let riskRows = [];
    let latestRiskRequest = 0;
    let lastAccess = null;
    const charts = heatLevels && window.createCommunityRiskCharts?.({heatLevels, toNumber, indexValue, formatNumber});

    const matrixLevelLabels = new Map([
        ['low', '低'], ['medium', '中'], ['high', '高'], ['very_high', '极高']
    ]);

    function safeText(value, fallback = '--') {
        if (value === undefined || value === null || value === '') {
            return fallback;
        }
        return String(value);
    }

    function toNumber(value, fallback = null) {
        if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) {
            return fallback;
        }
        const num = Number(value);
        if (!Number.isFinite(num)) {
            return fallback;
        }
        return num;
    }

    function formatNumber(value, digits = 1, fallback = '--') {
        const num = toNumber(value, null);
        if (num === null) {
            return fallback;
        }
        return num.toFixed(digits);
    }

    function formatPercent(value, digits = 1) {
        const num = toNumber(value, null);
        if (num === null) {
            return '--';
        }
        return `${num.toFixed(digits)}%`;
    }

    function escapeHtml(value) {
        return safeText(value, '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function coordinatePair(coords) {
        if (!Array.isArray(coords) || coords.length !== 2) return null;
        const [lon, lat] = coords.map(value => toNumber(value));
        if (lon === null || lat === null || Math.abs(lon) > 180 || Math.abs(lat) > 90) return null;
        return [lon, lat];
    }

    function getCoordForCommunity(row) {
        // 显式配置有误时保留缺测，不能混用另一套坐标系。
        return communityCoords.has(row.community)
            ? communityCoords.get(row.community) : coordinatePair([row.longitude, row.latitude]);
    }

    const missingLayer = { color: '#94a3b8', label: '数据不足' };
    const numericLayers = {
        vulnerability: {
            field: 'svi_percentile', unit: '%',
            bands: [
                { min: 80, color: '#1e3a8a', label: '脆弱性极高' },
                { min: 60, color: '#2563eb', label: '脆弱性较高' },
                { min: 40, color: '#0ea5e9', label: '脆弱性中等' },
                { min: 0, color: '#22c55e', label: '脆弱性较低' }
            ]
        },
        uncertainty: {
            field: 'uncertainty_index', unit: '',
            bands: [
                { min: 75, color: '#b91c1c', label: '不确定性很高' },
                { min: 55, color: '#ea580c', label: '不确定性较高' },
                { min: 35, color: '#f59e0b', label: '不确定性中等' },
                { min: 0, color: '#22c55e', label: '不确定性较低' }
            ]
        }
    };
    const hotspotBands = [
        { color: '#b91c1c', label: '热点(99%)' },
        { color: '#ef4444', label: '热点(95%)' },
        { color: '#3b82f6', label: '冷点(95%)' },
        { color: '#1d4ed8', label: '冷点(99%)' }
    ];
    const otherHotspots = ['无显著', '样本不足', '数据不足'];
    const otherHotspotColor = '#64748b';

    function indexValue(value) {
        const num = toNumber(value);
        return num !== null && num >= 0 && num <= 100 ? num : null;
    }

    function heatGrade(row) {
        const value = row.heatrisk_level;
        if (typeof value === 'string' && !/^\d$/.test(value.trim())) return null;
        const level = toNumber(value);
        return Number.isInteger(level) ? heatLevels[level] ?? null : null;
    }

    function heatGradeText(grade) {
        if (!grade) return missingLayer.label;
        return `${grade.level} (${grade.name})`;
    }

    function heatGradeLabel(grade) {
        return grade ? '项目综合风险等级 ' + heatGradeText(grade) : missingLayer.label;
    }

    function getLayerStyle(row, layerKey) {
        const scale = numericLayers[layerKey];
        if (scale) {
            const value = indexValue(row[scale.field]);
            if (value === null) return { ...missingLayer, valueText: '--' };
            const band = scale.bands.find(item => value >= item.min);
            return { ...band, valueText: Number(value.toFixed(1)) + scale.unit };
        }
        if (layerKey === 'hotspot') {
            const label = row.hotspot_category;
            const band = hotspotBands.find(item => item.label === label);
            const neutralLabel = otherHotspots.includes(label) ? label : missingLayer.label;
            const z = toNumber(row.hotspot_z);
            return {
                color: band ? band.color : otherHotspotColor,
                label: band ? band.label : neutralLabel,
                valueText: z === null ? '--' : 'z=' + z.toFixed(2)
            };
        }

        // 等级基于未舍入的指数。risk_index 只有一位小数，单独用来展示分数。
        const grade = heatGrade(row);
        return {
            color: grade ? grade.color : missingLayer.color,
            label: heatGradeLabel(grade),
            valueText: formatNumber(indexValue(row.risk_index), 1)
        };
    }

    function layerLegendItems(layerKey) {
        const scale = numericLayers[layerKey];
        if (scale) {
            const items = scale.bands.map((band, i) => {
                const upper = i > 0 ? scale.bands[i - 1].min : null;
                const range = upper === null ? '≥' + band.min
                    : band.min === 0 ? '<' + upper : band.min + ' 至 <' + upper;
                return { color: band.color, label: range + '：' + band.label };
            });
            return [...items, missingLayer];
        }
        if (layerKey === 'hotspot') {
            return [...hotspotBands, { color: otherHotspotColor, label: otherHotspots.join(' / ') }];
        }
        return [...heatLevels.map(grade => ({ color: grade.color, label: grade.description })), missingLayer];
    }

    function renderLayerLegend(layerKey) {
        const legend = document.getElementById('layerLegend');
        document.getElementById('heatLevelLegendNote').hidden = layerKey !== 'risk_index';
        legend.replaceChildren();

        layerLegendItems(layerKey).forEach(item => {
            const row = document.createElement('div');
            row.className = 'cr-legend-item';

            const color = document.createElement('span');
            color.className = 'cr-legend-color';
            color.style.backgroundColor = item.color;

            const text = document.createElement('span');
            text.textContent = item.label;

            row.appendChild(color);
            row.appendChild(text);
            legend.appendChild(row);
        });
    }

    function buildInfoWindowHtml(row, style, layerKey) {
        const historicalAvailable = row.historical_component_available === true;
        const rrText = historicalAvailable && row.sir !== null && row.sir !== undefined
            ? formatNumber(row.sir, 2)
            : '数据不足';
        const riskIndex = indexValue(row.risk_index);
        const grade = heatGrade(row);
        const actionHint = riskIndex === null ? '综合风险分值暂不可用。' : riskIndex >= 70
            ? '优先安排提醒和走访。'
            : riskIndex >= 40
                ? '持续关注，并提前确认避暑安排。'
                : '保持日常关注。';

        return [
            '<div class="cr-info-window" style="width:min(300px,calc(100vw - 72px));max-width:300px;padding:10px;">',
            `<div style="font-weight:700;color:${style.color};margin-bottom:8px;">${escapeHtml(row.community || '--')}</div>`,
            numericLayers[layerKey] ? `<div style="font-size:12px;margin-bottom:4px;">当前图层：<strong>${escapeHtml(style.label)}</strong></div>` : '',
            `<div style="font-size:12px;margin-bottom:4px;"><strong>${escapeHtml(grade ? heatGradeLabel(grade) : '项目综合风险等级：数据不足')}</strong></div>`,
            `<div style="font-size:12px;margin-bottom:4px;">综合风险：<strong>${formatNumber(riskIndex, 1)}</strong></div>`,
            `<div style="font-size:12px;margin-bottom:4px;">社区脆弱性：<strong>${formatPercent(indexValue(row.svi_percentile), 1)}</strong></div>`,
            `<div style="font-size:12px;margin-bottom:4px;">历史健康负担：<strong>${escapeHtml(rrText)}</strong></div>`,
            `<div style="font-size:12px;margin-bottom:6px;">热点状态：<strong>${escapeHtml(layerKey === 'hotspot' ? style.label : row.hotspot_category || '--')}</strong></div>`,
            `<div style="font-size:12px;color:#475569;border-top:1px solid #e5e7eb;padding-top:6px;">${escapeHtml(actionHint)}</div>`,
            '</div>'
        ].join('');
    }

    function describeRiskMapPoint(row, layerKey) {
        const coords = getCoordForCommunity(row);
        if (!row.community || !coords) return null;

        const style = getLayerStyle(row, layerKey);
        const shortName = safeText(row.community, '').slice(0, 4);
        const markerHtml = [
            `<div style="background:${style.color};color:#fff;border:2px solid #fff;border-radius:16px;`,
            'padding:4px 8px;font-size:11px;font-weight:700;box-shadow:0 2px 8px rgba(0,0,0,0.3);',
            'text-align:center;min-width:58px;">',
            `<div>${escapeHtml(shortName)}</div>`,
            `<div style="font-size:10px;opacity:0.9;">${escapeHtml(style.valueText)}</div>`,
            '</div>'
        ].join('');
        return {
            community: row.community, coords, color: style.color,
            risk: indexValue(row.risk_index) ?? 55,
            population: Math.max(0, toNumber(row.population, 0) || 0),
            markerHtml, popupHtml: buildInfoWindowHtml(row, style, layerKey)
        };
    }

    function bindMapFocus(element, community) {
        element.addEventListener('click', () => riskMap?.focus(community));
    }

    function showRankingNotice(text, className) {
        const notice = document.createElement('div');
        notice.className = className + ' p-3';
        notice.textContent = text;
        document.getElementById('community-list').replaceChildren(notice);
    }

    function renderRanking(rankings, layerKey) {
        if (!rankings || rankings.length === 0) {
            showRankingNotice('暂无社区风险数据', 'text-muted');
            return;
        }
        const container = document.getElementById('community-list');
        container.replaceChildren();

        rankings.forEach((row, index) => {
            const style = getLayerStyle(row, layerKey);
            const item = document.createElement('button');
            item.type = 'button';
            item.className = 'list-group-item cr-rank-item';
            item.style.borderLeftColor = style.color;
            item.setAttribute('aria-label', `定位到${row.community || '该社区'}并查看风险详情`);

            const title = document.createElement('div');
            title.className = 'd-flex justify-content-between align-items-center';

            const left = document.createElement('div');
            const badge = document.createElement('span');
            badge.className = 'badge bg-secondary me-2';
            badge.textContent = `#${row.rank || index + 1}`;
            const strong = document.createElement('strong');
            strong.textContent = row.community || '--';
            left.appendChild(badge);
            left.appendChild(strong);

            const level = document.createElement('span');
            level.className = 'badge';
            level.style.backgroundColor = style.color;
            level.textContent = style.label;

            title.appendChild(left);
            title.appendChild(level);

            const info = document.createElement('div');
            info.className = 'small text-muted mt-1';
            const probabilityText = row.probability_exceed_baseline === null
                || row.probability_exceed_baseline === undefined
                ? '数据不足'
                : formatPercent(row.probability_exceed_baseline * 100, 1);
            info.textContent = [
                `综合风险 ${formatNumber(indexValue(row.risk_index), 1)}`,
                `O/E ${row.sir === null || row.sir === undefined ? '--' : formatNumber(row.sir, 2)}`,
                `P(O/E>1) ${probabilityText}`
            ].join(' | ');

            item.appendChild(title);
            item.appendChild(info);
            bindMapFocus(item, row.community);
            container.appendChild(item);
        });
    }

    function renderSuggestions(suggestions) {
        const container = document.getElementById('managementSuggestions');
        container.replaceChildren();

        if (!suggestions || suggestions.length === 0) {
            const empty = document.createElement('p');
            empty.className = 'text-muted small mb-0';
            empty.textContent = '暂无建议';
            container.appendChild(empty);
            return;
        }

        suggestions.forEach(item => {
            const priorityClass = item.priority === 'high' ? 'danger'
                : item.priority === 'medium' ? 'warning'
                : 'secondary';
            const div = document.createElement('div');
            div.className = `alert alert-${priorityClass} py-2 mb-2`;
            div.innerHTML = `<strong>${escapeHtml(item.category || '建议')}</strong><br><small>${escapeHtml(item.advice || '')}</small>`;
            container.appendChild(div);
        });
    }

    function renderSummary(summary) {
        const total = toNumber(summary.total_communities, 0) || 0;
        const heatCounts = summary.heatrisk_counts || {};
        const hotspotCounts = summary.hotspot_counts || {};
        const highRisk = (toNumber(heatCounts['3'], 0) || 0) + (toNumber(heatCounts['4'], 0) || 0);
        const hotspotSig = (toNumber(hotspotCounts['热点(95%)'], 0) || 0)
            + (toNumber(hotspotCounts['热点(99%)'], 0) || 0)
            + (toNumber(hotspotCounts['冷点(95%)'], 0) || 0)
            + (toNumber(hotspotCounts['冷点(99%)'], 0) || 0);

        document.getElementById('kpiCommunities').textContent = total;
        document.getElementById('kpiHighRisk').textContent = highRisk;
        document.getElementById('kpiEquityPriority').textContent = safeText(summary.equity_priority_count, '--');
        document.getElementById('kpiHotspot').textContent = hotspotSig;

        const coverage = toNumber(summary.data_coverage_ratio, null);
        document.getElementById('kpiCoverage').textContent = coverage === null ? '--' : `${(coverage * 100).toFixed(1)}%`;

        document.getElementById('kpiUncertainty').textContent = formatNumber(summary.median_uncertainty_index, 1, '--');
        document.getElementById('kpiExcess').textContent = formatNumber(summary.total_expected_excess, 1, '--');

        const metaParts = [];
        if (summary.analysis_date) {
            metaParts.push(`日期 ${summary.analysis_date}`);
        }
        if (summary.window_days) {
            metaParts.push(`窗口 ${summary.window_days} 天`);
        }
        if (summary.matched_records !== undefined && summary.total_records !== undefined) {
            metaParts.push(`病例 ${summary.matched_records}/${summary.total_records}`);
        }
        document.getElementById('analysisMeta').textContent = metaParts.length ? metaParts.join(' | ') : '分析完成';
    }

    function matrixClassByScore(score) {
        if (score >= 12) {
            return 'cr-matrix-vhigh';
        }
        if (score >= 8) {
            return 'cr-matrix-high';
        }
        if (score >= 4) {
            return 'cr-matrix-medium';
        }
        return 'cr-matrix-low';
    }

    function renderImpactLikelihoodMatrix(matrix) {
        const body = document.getElementById('impactLikelihoodBody');
        body.replaceChildren();

        const impactLevels = matrix.impact_levels || [...matrixLevelLabels.keys()];
        const likelihoodLevels = matrix.likelihood_levels || [...matrixLevelLabels.keys()];
        const counts = matrix.counts || {};

        impactLevels.forEach((impactKey, impactIdx) => {
            const tr = document.createElement('tr');

            const th = document.createElement('th');
            th.textContent = matrixLevelLabels.get(impactKey) || impactKey;
            tr.appendChild(th);

            likelihoodLevels.forEach((likeKey, likeIdx) => {
                const td = document.createElement('td');
                const cellCount = toNumber(counts[impactKey] && counts[impactKey][likeKey], 0) || 0;
                const score = (impactIdx + 1) * (likeIdx + 1);
                td.className = `cr-matrix-cell ${matrixClassByScore(score)}`;
                td.innerHTML = `<div>${cellCount}</div><div class="small text-muted">${score}</div>`;
                tr.appendChild(td);
            });

            body.appendChild(tr);
        });
    }

    function renderEquityStratification(data) {
        const quartileBody = document.getElementById('equityQuartileBody');
        const priorityList = document.getElementById('equityPriorityList');
        quartileBody.replaceChildren();
        priorityList.replaceChildren();

        const quartiles = Array.isArray(data && data.quartiles) ? data.quartiles : [];
        const priorities = Array.isArray(data && data.priority_communities) ? data.priority_communities : [];

        if (!quartiles.length) {
            const tr = document.createElement('tr');
            tr.innerHTML = '<td colspan="5" class="text-muted">暂无分层数据</td>';
            quartileBody.appendChild(tr);
        } else {
            quartiles.forEach(item => {
                const tr = document.createElement('tr');
                tr.innerHTML = [
                    `<td>${escapeHtml(item.stratum || '--')}（${escapeHtml(item.label || '--')}）</td>`,
                    `<td>${escapeHtml(String(item.count ?? '--'))}</td>`,
                    `<td>${escapeHtml(formatNumber(item.avg_risk_index, 1, '--'))}</td>`,
                    `<td>${escapeHtml(String(item.high_heatrisk_count ?? '--'))}</td>`,
                    `<td>${escapeHtml(formatNumber(item.avg_uncertainty, 1, '--'))}</td>`
                ].join('');
                quartileBody.appendChild(tr);
            });
        }

        if (!priorities.length) {
            const empty = document.createElement('p');
            empty.className = 'text-muted small mb-0';
            empty.textContent = '暂无优先干预社区。';
            priorityList.appendChild(empty);
        } else {
            priorities.forEach(item => {
                const div = document.createElement('div');
                div.className = 'alert alert-warning py-2 mb-2';
                div.innerHTML = [
                    `<strong>${escapeHtml(item.community || '--')}</strong>`,
                    `<div class="small">分层 ${escapeHtml(item.equity_stratum || '--')} · SVI ${escapeHtml(formatNumber(item.svi_percentile, 1, '--'))}% · 风险 ${escapeHtml(formatNumber(item.risk_index, 1, '--'))}</div>`,
                    `<div class="small">${escapeHtml(item.recommended_action || '')}</div>`
                ].join('');
                priorityList.appendChild(div);
            });
        }
    }

    function renderDetailTable(rankings) {
        const body = document.getElementById('detailTableBody');
        body.replaceChildren();

        if (!rankings || rankings.length === 0) {
            const tr = document.createElement('tr');
            tr.innerHTML = '<td colspan="13" class="text-muted">暂无可显示数据</td>';
            body.appendChild(tr);
            return;
        }

        rankings.forEach((row, idx) => {
            const tr = document.createElement('tr');
            tr.style.cursor = 'pointer';
            bindMapFocus(tr, row.community);

            const sirText = row.sir === null || row.sir === undefined ? '--' : formatNumber(row.sir, 2);
            const ciText = (row.ci_low === null || row.ci_low === undefined || row.ci_high === null || row.ci_high === undefined)
                ? '--'
                : `[${formatNumber(row.ci_low, 2)}, ${formatNumber(row.ci_high, 2)}]`;
            const probabilityText = row.probability_exceed_baseline === null
                || row.probability_exceed_baseline === undefined
                ? '--'
                : formatPercent(row.probability_exceed_baseline * 100, 1);

            const cells = [
                row.rank || (idx + 1),
                row.community || '--',
                heatGradeText(heatGrade(row)),
                formatNumber(indexValue(row.risk_index), 1),
                formatPercent(indexValue(row.svi_percentile), 1),
                `${sirText} ${ciText}`,
                formatNumber(row.smoothed_sir, 2, '--'),
                probabilityText,
                row.hotspot_category || '--',
                `${matrixLevelLabels.get(row.impact_bucket) || row.impact_bucket || '--'} × ${matrixLevelLabels.get(row.likelihood_bucket) || row.likelihood_bucket || '--'}`,
                safeText(row.matrix_score, '--'),
                formatNumber(indexValue(row.uncertainty_index), 1),
                formatNumber(row.expected_excess_visits, 1, '--')
            ];

            cells.forEach(cell => {
                const td = document.createElement('td');
                td.textContent = cell;
                tr.appendChild(td);
            });

            body.appendChild(tr);
        });
    }

    function renderMethodology(lines) {
        const ul = document.getElementById('methodologyList');
        ul.replaceChildren();

        const methods = Array.isArray(lines) && lines.length > 0
            ? lines
            : ['暂无方法说明'];

        methods.forEach(line => {
            const li = document.createElement('li');
            li.textContent = line;
            ul.appendChild(li);
        });
    }

    function showUnavailableRisk(statusText, alertText, rankingText) {
        riskRows = [];
        if (lastAccess) lastAccess.filters = null;

        riskNotice.textContent = alertText;
        riskNotice.classList.remove('d-none');
        showRankingNotice(rankingText, 'text-warning');
        document.getElementById('analysisMeta').textContent = statusText;
        document.querySelectorAll('.community-risk-page .cr-kpi .value').forEach(value => {
            value.textContent = '--';
        });
        for (const [id, columns] of [['detailTableBody', 13], ['impactLikelihoodBody', 5], ['equityQuartileBody', 5]]) {
            const row = document.createElement('tr');
            const cell = document.createElement('td');
            cell.colSpan = columns;
            cell.className = 'text-muted';
            cell.textContent = statusText;
            row.appendChild(cell);
            document.getElementById(id).replaceChildren(row);
        }
        document.getElementById('equityPriorityList').textContent = statusText;
        document.getElementById('managementSuggestions').textContent = statusText;
        renderMethodology([statusText]);
        riskMap?.render();
        charts?.clear();
    }

    function renderAnalysis(data) {
        const summary = data.summary || {};
        // 旧版结果没有可用性标记。社区数、覆盖率和超额就诊数均可能合法为零。
        if (summary.data_available === false) {
            showUnavailableRisk('社区数据暂不可用', '当前范围内暂无可用于分析的社区数据，请稍后再试。',
                '社区数据可用后将显示排名。');
            return;
        }

        riskNotice.classList.add('d-none');
        riskNotice.textContent = '';

        const layerKey = layerSelect.value;
        riskRows = Array.isArray(data.rankings) ? data.rankings : [];
        renderLayerLegend(layerKey);
        riskMap?.render();
        renderRanking(riskRows, layerKey);
        renderSummary(summary);
        renderImpactLikelihoodMatrix(data.impact_likelihood_matrix || {});
        renderEquityStratification(data.equity_stratification || {});
        renderDetailTable(riskRows);
        charts?.render(riskRows, summary);
        renderMethodology(data.methodology || []);
        renderSuggestions(data.management_suggestions || []);
    }

    function clearInitialScope() {
        communityCoords?.clear();
        const all = document.createElement('option');
        all.value = '';
        all.textContent = '全部疾病';
        diseaseFilter.replaceChildren(all);
        diseaseFilter.value = '';
        diseaseFilter.disabled = true;
        document.getElementById('scopeReloadNotice').hidden = false;
    }

    function withdrawAccess(requestId, statusText, alertText, rankingText) {
        // 首屏病种和坐标属于最初的权限范围。即便更新的请求已经成功，也不能复用它们。
        const hadInitialScope = !diseaseFilter.disabled;
        if (hadInitialScope) clearInitialScope();

        if (lastAccess && requestId <= lastAccess.id) {
            const filters = lastAccess.filters;
            if (!hadInitialScope || !filters) return;
            if (!filters.disease) {
                riskMap?.render();
                return;
            }
            const retry = lastAccess.id === latestRiskRequest;
            showUnavailableRisk('健康类别已清除', '请按当前权限重新加载分析。', retry ? '等待更新排名。' : '请重新加载排名。');
            if (retry) loadRiskMap({...filters, disease: ''});
            return;
        }
        lastAccess = {id: requestId, denied: true};
        showUnavailableRisk(statusText, alertText, rankingText);
    }

    function redirectedToLogin(response) {
        if (!response.ok || !response.redirected) return false;
        const contentType = response.headers.get('Content-Type') || '';
        if (contentType.split(';')[0].trim().toLowerCase() !== 'text/html') return false;
        const destination = new URL(response.url);
        return destination.origin === window.location.origin && destination.pathname === loginPath;
    }

    async function loadRiskMap(retryFilters) {
        const requestId = ++latestRiskRequest;
        const payload = retryFilters || {
            analysis_date: document.getElementById('analysisDate').value,
            window_days: Number(document.getElementById('windowDays').value || 30),
            disease: diseaseFilter.disabled ? '' : diseaseFilter.value || ''
        };

        try {
            const response = await fetch('/api/community/risk-map-v2', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(payload)
            });
            if (response.status === 403) {
                withdrawAccess(requestId, '暂无查看权限', '当前账号无权查看社区风险分析。', '取得查看权限后可重新加载排名。');
                return;
            }
            if (response.status === 401 || redirectedToLogin(response)) {
                withdrawAccess(requestId, '请重新登录', '登录后可重新加载社区风险分析。', '请登录后查看社区排名。');
                return;
            }

            if (requestId !== latestRiskRequest && response.status !== 400) return;
            const data = await response.json();
            // 会话过期和令牌不匹配共用此响应，解析正文期间也可能收到新的授权结果。
            if (response.status === 400 && data?.success === false && data.error === 'CSRF token missing or invalid') {
                withdrawAccess(requestId, '请刷新页面', '页面验证已失效，请刷新后重新查看社区风险分析。', '请刷新页面后查看社区排名。');
                return;
            }
            if (requestId !== latestRiskRequest) return;
            if (!response.ok || data?.success !== true) {
                if (lastAccess?.denied) return;
                if (data?.error === 'weather_unavailable') {
                    showUnavailableRisk('天气更新中', '天气正在更新，社区风险暂不显示。你仍可查看避暑资源和居民反馈。',
                        '社区排序将在天气更新后显示。');
                    return;
                }
                throw new Error('社区风险请求失败');
            }
            // 请求发出后若撤回了首屏筛选，只以相同日期和时段补查一次全部疾病。
            if (payload.disease && diseaseFilter.disabled) {
                return loadRiskMap({...payload, disease: ''});
            }
            lastAccess = {id: requestId, filters: payload};
            renderAnalysis(data);
        } catch {
            if (requestId !== latestRiskRequest || lastAccess?.denied) return;
            console.warn('社区风险地图加载失败');
            showRankingNotice('暂时无法加载社区风险，请稍后再试。', 'text-danger');
        }
    }

    const filterForm = document.getElementById('riskFilterForm');
    filterForm.addEventListener('submit', event => {
        event.preventDefault();
        if (communityCoords) loadRiskMap();
    });
    if (!communityCoords) {
        clearInitialScope();
        for (const control of filterForm.elements) {
            control.value = '';
            control.disabled = true;
        }
        showUnavailableRisk('请刷新页面', '社区风险页面配置暂不可用，请刷新页面后重新查看。',
            '请刷新页面后查看社区排名。');
        document.getElementById('map').textContent = '请刷新页面后查看社区地图。';
        return;
    }

    layerSelect.addEventListener('change', () => {
        renderLayerLegend(layerSelect.value);
        if (riskRows.length) {
            riskMap?.render();
            renderRanking(riskRows, layerSelect.value);
        }
    });

    renderLayerLegend(layerSelect.value);
    loadRiskMap();
    riskMap = window.createCommunityRiskMap?.(() => {
        const layerKey = layerSelect.value;
        return riskRows.map(row => describeRiskMapPoint(row, layerKey)).filter(Boolean);
    });
})();

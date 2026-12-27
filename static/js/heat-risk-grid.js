// 只装配经过完整性检查的评分与几何。所有索引归本次调用，页面决定何时采用。
window.heatRiskGrid = (function (geo) {
    'use strict';

    function isLevel(value) {
        return Number.isInteger(value) && value >= 0 && value <= 4;
    }

    function prepareGrid(geojson, workbench, levels) {
        if (!geojson || geojson.type !== 'FeatureCollection' || !Array.isArray(geojson.features)) {
            throw new Error('网格 GeoJSON 无效');
        }
        if (!workbench || !workbench.metadata || !workbench.cells || !Array.isArray(workbench.cells.cell_id)) {
            throw new Error('风险分数据无效');
        }
        if (!Array.isArray(levels) || levels.length !== 5
            || !levels.every(row => Array.isArray(row) && row.length === 5 && row.every(isLevel))) {
            throw new Error('逐日风险矩阵无效');
        }
        const fields = workbench.cells;
        if (!fields.cell_id.length) throw new Error('网格为空');

        // 先按评分行序建立唯一索引，几何可乱序，直接写入最终位置。
        const cellById = new Map();
        for (const [i, id] of fields.cell_id.entries()) {
            // 与 Python 的判空规则一致，有内容的原始标识不能被裁剪。
            if (typeof id !== 'string' || !/[^\s\u001c-\u001f\u0085]/u.test(id) || cellById.has(id)) {
                throw new Error('评分网格 ID 无效或重复');
            }
            cellById.set(id, i);
        }

        const spatial = geojson.metadata.spatial_definition;
        const cells = new Array(cellById.size);
        let boundary;
        for (const feature of geojson.features) {
            const p = feature.properties;
            if (p.feature_type === 'study_boundary' && !boundary) boundary = feature;
            if (p.feature_type !== 'modis_cell') continue;
            const cellId = p.cell_id;
            const i = cellById.get(cellId);
            if (i === undefined || cells[i]) throw new Error('几何网格 ID 未匹配或重复');
            const bounds = geo.rectifiedBounds(spatial, p);
            if (!bounds) throw new Error('正交网格边界无法绘制');
            const cell = {
                i,
                id: cellId,
                p,
                lon: p.center_lon_wgs84,
                lat: p.center_lat_wgs84,
                row: p.modis_row_0based,
                col: p.modis_col_0based,
                ...bounds,
                township: fields.township[i],
                townshipMethod: fields.township_method[i],
                land: fields.land[i] === 1,
                scored: fields.scored[i] === 1,
                facility: fields.facility[i],
                facility_km: fields.facility_km[i],
                hazard_pct: fields.hazard_pct[i],
                exposure_pct: fields.exposure_pct[i],
                vulnerability_pct: fields.vulnerability_pct[i],
                shade_deficit_pct: fields.shade_deficit_pct[i],
                built_pct: fields.built_pct[i],
                access_pct: fields.access_pct[i],
                score: fields.score[i],
                level: fields.level[i],
                bivariate: fields.bivariate[i],
                gi_z: fields.gi_z[i],
                gi_bin: fields.gi_bin[i],
                top_pct: fields.top_pct[i],
                top_pct_p05: fields.top_pct_p05[i],
                top_pct_p95: fields.top_pct_p95[i]
            };
            if (cell.scored && !isLevel(cell.level)) throw new Error('已评分网格缺少有效静态等级');
            cells[i] = cell;
        }

        // 按评分顺序构造邻接索引，同时检查是否有评分缺少几何。
        const cellByRowCol = new Map();
        for (const cell of cells) {
            if (!cell) throw new Error('评分网格缺少几何');
            cellByRowCol.set(`${cell.row}:${cell.col}`, cell.i);
        }
        return {
            dailyLevels: levels, meta: workbench.metadata, cellMeta: geojson.metadata, boundary,
            cells, cellById, cellByRowCol, townships: workbench.townships.features, facilities: workbench.facilities,
        };
    }

    return Object.freeze({prepareGrid, isLevel});
})(window.heatGridGeometry);

# -*- coding: utf-8 -*-
"""都昌县热风险医生工作台：综合风险分构建、每日危险等级与页面渲染。

构建阶段（离线，结果提交到仓库）：
    读取已发布的 1 km 热暴露 GeoJSON、OSM 乡镇边界和都昌逐日气象，
    按 IPCC AR6“危险性 × 暴露 × 脆弱性”框架生成网格综合风险分，
    并计算 Getis-Ord Gi* 热点、权重扰动排名稳定性、乡镇汇总和医疗点可达距离。

运行阶段（请求时）：
    读取 7 天预报，按中国气象局高温口径与本地热夜阈值给出逐日危险等级，
    再与网格静态风险组合成逐日风险，用于村级巡访优先排序。

旧版 GIS 页面与其 GeoJSON 保持不变，可通过 HEAT_EXPOSURE_GIS_UI=legacy 回滚。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CELLS_GEOJSON_FILENAME = "data/gis/duchang_heat_exposure_cells.geojson"
WORKBENCH_FILENAME = "data/gis/duchang_heat_risk_workbench.json"
TOWNSHIPS_SOURCE_PATH = PROJECT_ROOT / "data/gis/duchang_townships_osm.geojson"
CLIMATE_SOURCE_PATH = PROJECT_ROOT / "data/raw/逐日数据.csv"

SCHEMA_VERSION = "2.0.0"
WATER_MASK_PCT = 50.0
LEVEL_BREAKS = (20.0, 40.0, 60.0, 80.0)
STABILITY_PERTURBATION = 0.20
STABILITY_DRAWS = 500
STABILITY_SEED = 20260926
STABLE_RANK_SPAN_PCT = 20.0
GI_FDR_Q = 0.05
GI_FDR_Q_STRONG = 0.01
EARTH_RADIUS_KM = 6371.0088

# 五级配色沿用站内风险色（yilao.css --yl-risk-*），顺序与 NWS HeatRisk 一致：绿、黄、橙、红、深红。
RISK_LEVELS = [
    {"level": 0, "label": "较低", "color": "#CFE3C8"},
    {"level": 1, "label": "轻度", "color": "#F6D77E"},
    {"level": 2, "label": "中度", "color": "#EE7E2D"},
    {"level": 3, "label": "高", "color": "#C7472E"},
    {"level": 4, "label": "极高", "color": "#7A2418"},
]

# 3×3 双变量配色（Stevens 方案）：字母为地表温度三分位，数字为 65+ 比例三分位。
BIVARIATE_PALETTE = {
    "a1": "#e8e8e8", "b1": "#e4acac", "c1": "#c85a5a",
    "a2": "#b0d5df", "b2": "#ad9ea5", "c2": "#985356",
    "a3": "#64acbe", "b3": "#627f8c", "c3": "#574249",
}

# 中国气象局高温预警口径：35 °C 为高温日，37 °C 橙色，40 °C 红色。
HAZARD_LEVELS = [
    {"level": 0, "label": "无高温", "rule": "最高气温 < 33 °C"},
    {"level": 1, "label": "偏热关注", "rule": "最高气温 33–34.9 °C"},
    {"level": 2, "label": "高温", "rule": "最高气温 ≥ 35 °C（黄色预警量级）"},
    {"level": 3, "label": "严重高温", "rule": "最高气温 ≥ 37 °C（橙色预警量级）"},
    {"level": 4, "label": "极端高温", "rule": "最高气温 ≥ 40 °C（红色预警量级）"},
]
HEATWAVE_MIN_DAYS = 3
HOT_DAY_C = 35.0

# 照护提示跟随县级逐日预报。静态网格用于安排复核，不能给个人开具处置方案。
FLUID_NOTE = "补水按个人医嘱。限水或服用利尿剂者先问医生，不自行改水量或用药。"
EMERGENCY_NOTE = "高温中出现意识模糊、昏倒或抽搐，立即拨 120，移至阴凉处并尽快降温。有人陪着，不给意识不清者喂水。热射病有汗也可能发生。"
ACTION_CARDS = {
    0: {
        "title": "常规随访",
        "doctor": ["维持原有随访安排，另看官方预警与个人情况。"],
        "caregiver": ["出发前再查目的地和返程天气，留意屋内是否闷热。", FLUID_NOTE],
    },
    1: {
        "title": "出门前再核对",
        "doctor": ["与独居、行动不便者确认联系时间和可纳凉地点。"],
        "caregiver": ["把散步、买菜尽量挪到较凉时段，安排途中休息。", FLUID_NOTE],
    },
    2: {
        "title": "调整时段，约好联系",
        "doctor": ["先联系缺少降温条件或平时独居的人，确认家属何时能到。", FLUID_NOTE],
        "caregiver": ["避开当天最热时段外出或干重活，约好谁去看看老人。", "出发前先确认纳凉处在计划到访时段开放、往返方便。", FLUID_NOTE],
    },
    3: {
        "title": "减少外出，落实照看",
        "doctor": ["结合实际情况核对独居者和出行困难者的照护安排，必要时协调上门。", EMERGENCY_NOTE],
        "caregiver": ["尽量推迟非必要外出。屋里持续闷热时，陪老人去已确认开放、有降温条件的地方。", "晚上再看看屋里是否凉下来。", FLUID_NOTE],
    },
    4: {
        "title": "优先安排降温和陪护",
        "doctor": ["核对当地应急安排，优先确认失联、独居或无降温条件者是否需要帮助。", EMERGENCY_NOTE],
        "caregiver": ["避开高温时段外出和劳作，必要出行先安排接送。", "确认有凉快的地方可去，并约好白天和晚上由谁照看。", FLUID_NOTE],
    },
}

SOURCE_NOTES = [
    {"topic": "风险框架", "citation": "IPCC AR6 WGII Chapter 1", "url": "https://www.ipcc.ch/report/ar6/wg2/chapter/chapter-1/"},
    {"topic": "网格热风险方法先例", "citation": "Morabito et al., PLOS ONE 2015", "url": "https://journals.plos.org/plosone/article?id=10.1371%2Fjournal.pone.0127277"},
    {"topic": "赣北 1 km 热风险", "citation": "Zheng et al., IJERPH 2020", "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC7559026/"},
    {"topic": "逐日分级与行动卡", "citation": "NWS HeatRisk", "url": "https://www.wpc.ncep.noaa.gov/heatrisk/"},
    {"topic": "影响 × 可能性矩阵", "citation": "UKHSA Heat-Health Alerting", "url": "https://www.gov.uk/guidance/heat-health-alerting-system"},
    {"topic": "热夜对 65 岁以上人群的影响", "citation": "Wu et al. 2025", "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12514547/"},
    {"topic": "热浪与老年死亡", "citation": "Pan et al. 2023", "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC10063284/"},
    {"topic": "热点分析", "citation": "Getis-Ord Gi*（Esri 方法说明）", "url": "https://doc.esri.com/en/arcgis-pro/latest/tool-reference/spatial-statistics/h-how-hot-spot-analysis-getis-ord-gi-spatial-stati.html"},
    {"topic": "指数排名敏感性", "citation": "Tate 2012, Natural Hazards", "url": "https://link.springer.com/article/10.1007/s11069-012-0152-2"},
    {"topic": "乡镇边界与驻地", "citation": "OpenStreetMap（ODbL）", "url": "https://www.openstreetmap.org/copyright"},
]


# ---------------------------------------------------------------------------
# 坐标：WGS84 与 GCJ-02 互转（站内高德坐标为 GCJ-02）
# ---------------------------------------------------------------------------

_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323


def _gcj_delta(lon: float, lat: float) -> tuple[float, float]:
    x, y = lon - 105.0, lat - 35.0
    d_lat = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    d_lat += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    d_lat += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    d_lat += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    d_lon = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    d_lon += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    d_lon += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    d_lon += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    rad_lat = lat / 180.0 * math.pi
    magic = 1 - _GCJ_EE * math.sin(rad_lat) ** 2
    sqrt_magic = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((_GCJ_A * (1 - _GCJ_EE)) / (magic * sqrt_magic) * math.pi)
    d_lon = (d_lon * 180.0) / (_GCJ_A / sqrt_magic * math.cos(rad_lat) * math.pi)
    return d_lon, d_lat


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """WGS84 → GCJ-02（国测局加偏公式）。"""
    d_lon, d_lat = _gcj_delta(lon, lat)
    return lon + d_lon, lat + d_lat


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    """GCJ-02 → WGS84，迭代反解，残差约 0.01 m。"""
    w_lon, w_lat = lon, lat
    for _ in range(12):
        g_lon, g_lat = wgs84_to_gcj02(w_lon, w_lat)
        w_lon -= g_lon - lon
        w_lat -= g_lat - lat
    return w_lon, w_lat


def haversine_km(lon_a: float, lat_a: float, lon_b: float, lat_b: float) -> float:
    lon_a, lat_a, lon_b, lat_b = map(math.radians, (lon_a, lat_a, lon_b, lat_b))
    h = math.sin((lat_b - lat_a) / 2) ** 2 + math.cos(lat_a) * math.cos(lat_b) * math.sin((lon_b - lon_a) / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))


# ---------------------------------------------------------------------------
# 构建：综合风险分
# ---------------------------------------------------------------------------

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _percentile_rank(values):
    """平均秩百分位，取值 (0, 1]，并列值共享同一秩。"""
    import numpy as np
    from scipy.stats import rankdata

    values = np.asarray(values, dtype=float)
    return rankdata(values, method="average") / len(values)


def _points_in_ring(lons, lats, ring):
    """射线法判断点是否落在单个环内（numpy 向量化）。"""
    import numpy as np

    inside = np.zeros(len(lons), dtype=bool)
    xs = [point[0] for point in ring]
    ys = [point[1] for point in ring]
    count = len(ring)
    j = count - 1
    for i in range(count):
        xi, yi, xj, yj = xs[i], ys[i], xs[j], ys[j]
        crosses = (yi > lats) != (yj > lats)
        if yj != yi:
            x_cross = (xj - xi) * (lats - yi) / (yj - yi) + xi
            inside ^= crosses & (lons < x_cross)
        j = i
    return inside


def _points_in_geometry(lons, lats, geometry):
    import numpy as np

    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    inside = np.zeros(len(lons), dtype=bool)
    for polygon in polygons:
        shell = _points_in_ring(lons, lats, polygon[0])
        for hole in polygon[1:]:
            shell &= ~_points_in_ring(lons, lats, hole)
        inside |= shell
    return inside


def _build_facilities(townships: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """医疗点：OSM 精确点优先，其余按“一乡一卫生院”放在乡镇驻地近似位置。"""
    exact = {
        "蔡岭镇": {
            "name": "都昌县蔡岭中心卫生院",
            "lon": 116.3935165,
            "lat": 29.4802228,
            "source": "OSM way 1485918607 amenity=hospital",
            "precision": "exact",
        },
    }
    facilities = []
    for township in townships:
        properties = township["properties"]
        name = properties["name_zh"]
        if name in exact:
            item = exact[name]
            facilities.append({**item, "township": name, "kind": "township_health_center"})
            continue
        is_county_seat = name == "都昌镇"
        facilities.append({
            "name": "都昌县城医疗机构（县城驻地近似）" if is_county_seat else f"{name}卫生院（驻地近似）",
            "township": name,
            "kind": "county_medical_center" if is_county_seat else "township_health_center",
            "lon": properties["seat_lon_wgs84"],
            "lat": properties["seat_lat_wgs84"],
            "source": f"OSM node {properties['seat_osm_node']} admin_centre",
            "precision": "township_seat",
        })
    return facilities


def _gi_star(values, rows, cols):
    """Getis-Ord Gi*：Queen 8 邻域并包含自身，二值权重，解析 z 值。"""
    import numpy as np

    values = np.asarray(values, dtype=float)
    n = len(values)
    index = {(int(r), int(c)): i for i, (r, c) in enumerate(zip(rows, cols))}
    mean = values.mean()
    std = math.sqrt(max((values ** 2).mean() - mean ** 2, 1e-12))
    z_scores = np.zeros(n)
    for i, (r, c) in enumerate(zip(rows, cols)):
        members = [
            index[(int(r) + dr, int(c) + dc)]
            for dr in (-1, 0, 1)
            for dc in (-1, 0, 1)
            if (int(r) + dr, int(c) + dc) in index
        ]
        weight = len(members)
        local_sum = values[members].sum()
        denominator = std * math.sqrt((n * weight - weight ** 2) / (n - 1))
        z_scores[i] = 0.0 if denominator == 0 else (local_sum - mean * weight) / denominator
    return z_scores


def _benjamini_hochberg(p_values, q):
    """返回 BH 校正后显著的布尔数组。"""
    import numpy as np

    p_values = np.asarray(p_values, dtype=float)
    n = len(p_values)
    order = np.argsort(p_values)
    thresholds = q * (np.arange(1, n + 1) / n)
    passed = p_values[order] <= thresholds
    significant = np.zeros(n, dtype=bool)
    if passed.any():
        cutoff = np.max(np.nonzero(passed)[0])
        significant[order[: cutoff + 1]] = True
    return significant


def _read_climate_thresholds(path: Path) -> dict[str, Any]:
    """从都昌逐日气象计算热夜阈值（全年日最低气温第 95 百分位）。"""
    import numpy as np

    tmin_column = "2米最低气温 (多源融合)(°C)"
    tmax_column = "2米最高气温 (多源融合)(°C)"
    tmins, tmaxs, dates = [], [], []
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            try:
                tmins.append(float(row[tmin_column]))
                tmaxs.append(float(row[tmax_column]))
                dates.append(row["日期"])
            except (KeyError, TypeError, ValueError):
                continue
    tmins_arr = np.asarray(tmins)
    tmaxs_arr = np.asarray(tmaxs)
    return {
        "hot_night_tmin_c": round(float(np.percentile(tmins_arr, 95)), 1),
        "hot_night_rule": "日最低气温 ≥ 都昌全年日最低气温第 95 百分位",
        "hot_day_tmax_c": HOT_DAY_C,
        "heatwave_min_days": HEATWAVE_MIN_DAYS,
        "climate_sample": {
            "source": "data/raw/逐日数据.csv（多源融合再分析，都昌县城点位）",
            "start": min(dates),
            "end": max(dates),
            "days": len(dates),
            "days_tmax_ge_35": int((tmaxs_arr >= 35).sum()),
            "days_tmax_ge_37": int((tmaxs_arr >= 37).sum()),
        },
    }


def build_workbench_data(
    cells_path: Path,
    townships_path: Path,
    climate_path: Path,
    output_path: Path,
    draws: int = STABILITY_DRAWS,
    seed: int = STABILITY_SEED,
) -> dict[str, Any]:
    """从已发布的网格 GeoJSON 生成医生工作台所需的风险数据。"""
    import numpy as np
    from scipy.stats import norm, rankdata

    collection = json.loads(cells_path.read_text(encoding="utf-8"))
    township_collection = json.loads(townships_path.read_text(encoding="utf-8"))
    townships = township_collection["features"]
    cells = [f for f in collection["features"] if f["properties"]["feature_type"] == "modis_cell"]
    props = [f["properties"] for f in cells]
    n = len(cells)

    def column(key):
        return np.array([np.nan if p.get(key) is None else float(p[key]) for p in props])

    lons, lats = column("center_lon_wgs84"), column("center_lat_wgs84")
    rows = np.array([p["modis_row_0based"] for p in props])
    cols = np.array([p["modis_col_0based"] for p in props])
    lst, age = column("q3_lst_c_mean"), column("age65_share_pct")
    tree, built, water = column("tree_cover_pct"), column("built_up_pct"), column("permanent_water_pct")

    land = water < WATER_MASK_PCT
    scored = land & ~np.isnan(age) & ~np.isnan(lst)

    # 乡镇归属：中心点落在 OSM 多边形内；落在多边形缝隙时取最近驻地。
    township_index = np.full(n, -1)
    for t_idx, township in enumerate(townships):
        hit = _points_in_geometry(lons, lats, township["geometry"]) & (township_index < 0)
        township_index[hit] = t_idx
    seat_lons = np.array([t["properties"]["seat_lon_wgs84"] for t in townships])
    seat_lats = np.array([t["properties"]["seat_lat_wgs84"] for t in townships])
    unassigned = np.nonzero(township_index < 0)[0]
    for i in unassigned:
        distances = [haversine_km(lons[i], lats[i], sl, sa) for sl, sa in zip(seat_lons, seat_lats)]
        township_index[i] = int(np.argmin(distances))
    township_method = np.where(np.isin(np.arange(n), unassigned), "nearest_seat", "polygon")

    facilities = _build_facilities(townships)
    facility_km = np.zeros(n)
    facility_idx = np.zeros(n, dtype=int)
    for i in range(n):
        distances = [haversine_km(lons[i], lats[i], f["lon"], f["lat"]) for f in facilities]
        facility_idx[i] = int(np.argmin(distances))
        facility_km[i] = distances[facility_idx[i]]

    # 各分量在“有人居住的陆地网格”内取百分位。
    s_idx = np.nonzero(scored)[0]
    hazard = _percentile_rank(lst[s_idx])
    exposure = _percentile_rank(age[s_idx])
    shade_deficit = _percentile_rank(100.0 - tree[s_idx])
    built_share = _percentile_rank(built[s_idx])
    access = _percentile_rank(facility_km[s_idx])
    vulnerability = _percentile_rank((shade_deficit + built_share + access) / 3.0)
    components = np.vstack([hazard, exposure, vulnerability])
    score = np.round(100.0 * np.prod(components ** (1.0 / 3.0), axis=0), 1)
    # 等级按发布的一位小数分值划分，避免页面显示分值与等级不一致。
    level = np.digitize(score, LEVEL_BREAKS)

    # 双变量三分位。
    lst_breaks = np.quantile(lst[s_idx], [1 / 3, 2 / 3])
    age_breaks = np.quantile(age[s_idx], [1 / 3, 2 / 3])
    lst_class = np.digitize(lst[s_idx], lst_breaks)
    age_class = np.digitize(age[s_idx], age_breaks)
    bivariate = [f"{'abc'[a]}{b + 1}" for a, b in zip(lst_class, age_class)]

    # Gi* 热点，BH FDR 校正。
    gi_z = _gi_star(score, rows[s_idx], cols[s_idx])
    gi_p = 2 * norm.sf(np.abs(gi_z))
    sig_05 = _benjamini_hochberg(gi_p, GI_FDR_Q)
    sig_01 = _benjamini_hochberg(gi_p, GI_FDR_Q_STRONG)
    gi_bin = np.where(sig_01, 2, np.where(sig_05, 1, 0)) * np.sign(gi_z).astype(int)

    # 权重 ±20% 扰动下的排名区间（“前 x%”）。
    rng = np.random.default_rng(seed)
    m = len(s_idx)
    top_share_draws = np.zeros((draws, m))
    log_components = np.log(components)
    for d in range(draws):
        weights = (1 / 3) * (1 + rng.uniform(-STABILITY_PERTURBATION, STABILITY_PERTURBATION, 3))
        weights /= weights.sum()
        draw_score = weights @ log_components
        # 并列分值共享最优名次；argsort 对并列值的顺序依赖 CPU 与 numpy 实现，会导致结果不可复现。
        top_share_draws[d] = rankdata(-draw_score, method="min") / m * 100.0
    top_share = rankdata(-score, method="min") / m * 100.0
    top_p05 = np.percentile(top_share_draws, 5, axis=0)
    top_p95 = np.percentile(top_share_draws, 95, axis=0)

    def blank(fill=None):
        return [fill] * n

    fields = {
        "cell_id": [p["cell_id"] for p in props],
        "township": township_index.tolist(),
        "township_method": township_method.tolist(),
        "land": land.astype(int).tolist(),
        "scored": scored.astype(int).tolist(),
        "facility": facility_idx.tolist(),
        "facility_km": np.round(facility_km, 2).tolist(),
        "hazard_pct": blank(), "exposure_pct": blank(), "vulnerability_pct": blank(),
        "shade_deficit_pct": blank(), "built_pct": blank(), "access_pct": blank(),
        "score": blank(), "level": blank(), "bivariate": blank(),
        "gi_z": blank(), "gi_bin": blank(0),
        "top_pct": blank(), "top_pct_p05": blank(), "top_pct_p95": blank(),
    }
    for k, i in enumerate(s_idx):
        fields["hazard_pct"][i] = round(float(hazard[k]) * 100, 2)
        fields["exposure_pct"][i] = round(float(exposure[k]) * 100, 2)
        fields["vulnerability_pct"][i] = round(float(vulnerability[k]) * 100, 2)
        fields["shade_deficit_pct"][i] = round(float(shade_deficit[k]) * 100, 2)
        fields["built_pct"][i] = round(float(built_share[k]) * 100, 2)
        fields["access_pct"][i] = round(float(access[k]) * 100, 2)
        fields["score"][i] = round(float(score[k]), 1)
        fields["level"][i] = int(level[k])
        fields["bivariate"][i] = bivariate[k]
        fields["gi_z"][i] = round(float(gi_z[k]), 2)
        fields["gi_bin"][i] = int(gi_bin[k])
        fields["top_pct"][i] = round(float(top_share[k]), 1)
        fields["top_pct_p05"][i] = round(float(top_p05[k]), 1)
        fields["top_pct_p95"][i] = round(float(top_p95[k]), 1)

    township_features = []
    for t_idx, township in enumerate(townships):
        members = np.nonzero(township_index == t_idx)[0]
        scored_members = [i for i in members if scored[i]]
        scores = [fields["score"][i] for i in scored_members]
        township_features.append({
            "type": "Feature",
            "id": township["id"],
            "geometry": township["geometry"],
            "properties": {
                **township["properties"],
                "index": t_idx,
                "cells": int(len(members)),
                "land_cells": int(land[members].sum()),
                "scored_cells": len(scored_members),
                "mean_score": round(float(np.mean(scores)), 1) if scores else None,
                "p90_score": round(float(np.percentile(scores, 90)), 1) if scores else None,
                "high_cells": int(sum(1 for i in scored_members if fields["level"][i] >= 3)),
                "hotspot_cells": int(sum(1 for i in scored_members if fields["gi_bin"][i] > 0)),
            },
        })

    level_counts = np.bincount(level, minlength=5).tolist()
    metadata = {
        "title": "都昌县热风险医生工作台数据",
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "base_geojson": CELLS_GEOJSON_FILENAME,
        "counts": {
            "cells": n,
            "water_masked_cells": int((~land).sum()),
            "land_cells": int(land.sum()),
            "scored_cells": int(scored.sum()),
            "level_counts": level_counts,
            "hotspot_cells": int((gi_bin > 0).sum()),
            "coldspot_cells": int((gi_bin < 0).sum()),
            "township_gap_cells": int(len(unassigned)),
        },
        "water_mask": {
            "rule": f"近似永久水域比例 ≥ {WATER_MASK_PCT:.0f}% 的网格视为湖面，不参与评分与分级",
            "threshold_pct": WATER_MASK_PCT,
        },
        "score_method": {
            "framework": "IPCC AR6：风险 = 危险性 × 暴露 × 脆弱性",
            "population": "有人居住的陆地网格（正人口支持且水域 < 50%）",
            "normalization": "各分量在评分网格内取平均秩百分位 (0, 1]",
            "hazard": "Aqua 白天晴空地表温度均值（2020–2024 夏季）",
            "exposure": "ASPECT 65 岁及以上人口比例",
            "vulnerability": "树荫缺口（100 − 树木覆盖）、建成区比例、到最近医疗点距离三者百分位均值，再取百分位",
            "combination": "三项等权几何平均 × 100",
            "weights": {"hazard": 1 / 3, "exposure": 1 / 3, "vulnerability": 1 / 3},
            "level_breaks": list(LEVEL_BREAKS),
            "levels": RISK_LEVELS,
            "limitation": "65+ 为比例而非人数；地表温度不等于气温；尚未用本地就诊结局验证。",
        },
        "bivariate": {
            "x": "晴空地表温度三分位（a 低 → c 高）",
            "y": "65+ 人口比例三分位（1 低 → 3 高）",
            "lst_breaks_c": [round(float(v), 2) for v in lst_breaks],
            "age65_breaks_pct": [round(float(v), 2) for v in age_breaks],
            "palette": BIVARIATE_PALETTE,
        },
        "hotspot": {
            "method": "Getis-Ord Gi*，Queen 8 邻域含自身，二值权重，解析 z 值",
            "variable": "综合风险分",
            "multiple_testing": f"Benjamini–Hochberg FDR，q = {GI_FDR_Q}（强显著 q = {GI_FDR_Q_STRONG}）",
            "gi_bin": "2 强显著热点，1 显著热点，0 不显著，负值为冷点",
        },
        "stability": {
            "method": f"三项权重各自随机扰动 ±{STABILITY_PERTURBATION:.0%} 后归一化，重算 {draws} 次排名",
            "seed": seed,
            "draws": draws,
            "reported": "全县排名“前 x%”的第 5 与第 95 百分位；并列分值共享最优名次",
            "stable_span_pct": STABLE_RANK_SPAN_PCT,
        },
        "facilities": {
            "rule": "一乡一卫生院：OSM 精确点优先，其余放在 OSM 乡镇驻地点，仅作近似可达距离",
            "distance": "网格中心到最近医疗点的球面直线距离（km）",
        },
        "townships": {
            "source": township_collection.get("metadata", {}),
            "assignment": "网格中心点落入 OSM 乡镇多边形；落在多边形缝隙时取最近乡镇驻地",
        },
        "daily": {
            **_read_climate_thresholds(climate_path),
            "hazard_levels": HAZARD_LEVELS,
            "escalation": "当日最低气温达到热夜阈值，或已连续 ≥ 3 天最高气温 ≥ 35 °C 时，危险等级上调一级（最高 4 级）",
            "matrix": "危险等级为 0 时当日风险为 0；否则按静态风险等级调整：静态 0–1 级 −1，2 级不变，3–4 级 +1，结果限定在 1–4 级",
        },
        "action_cards": ACTION_CARDS,
        "sources": SOURCE_NOTES,
        "input_fingerprints": [
            {"logical_name": Path(CELLS_GEOJSON_FILENAME).name, "sha256": _sha256(cells_path)},
            {"logical_name": townships_path.name, "sha256": _sha256(townships_path)},
            {"logical_name": climate_path.name, "sha256": _sha256(climate_path)},
        ],
    }

    payload = {
        "metadata": metadata,
        "cells": fields,
        "townships": {"type": "FeatureCollection", "features": township_features},
        "facilities": facilities,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return payload


# ---------------------------------------------------------------------------
# 运行：逐日危险等级与村级优先排序
# ---------------------------------------------------------------------------

def _to_float(value):
    try:
        if value is None or value == "" or isinstance(value, bool):
            return None
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def base_hazard_level(tmax: float | None) -> int | None:
    tmax = _to_float(tmax)
    if tmax is None:
        return None
    if tmax >= 40:
        return 4
    if tmax >= 37:
        return 3
    if tmax >= 35:
        return 2
    if tmax >= 33:
        return 1
    return 0


HotHistory = int | tuple[bool | None, bool | None] | None


def _advance_run(bounds, hot):
    """沿完整日历递推能影响第 3 天分档的连热天数上下界。"""
    lo, hi = bounds
    if hot is False:
        return 0, 0
    return (lo + 1 if hot is True else 0), hi + 1


def _previous_runs(history: HotHistory) -> tuple[int, int]:
    """可显式传入已核天数或前日、昨日的高温标记。未知绝不能填零。"""
    if type(history) is int and history >= 0:
        return history, history
    if isinstance(history, tuple) and len(history) == HEATWAVE_MIN_DAYS - 1:
        bounds = (0, 0)
        for hot in history:
            bounds = _advance_run(bounds, hot)
        return bounds
    return 0, HEATWAVE_MIN_DAYS - 1


def classify_daily_hazard(
    forecast: Iterable[dict[str, Any]],
    hot_night_tmin_c: float,
    prior_hot_days: HotHistory = None,
) -> list[dict[str, Any]]:
    """同一天所有可行历史得出同一等级时才给出定级。

    仅回溯分档需要的最近两天。区间表示模型可能分档，不是概率区间。
    hot_night 字段保留兼容性，依据是日最低温，不能据此还原整夜暴露。
    """
    results = []
    bounds = _previous_runs(prior_hot_days)
    threshold = _to_float(hot_night_tmin_c)
    for entry in forecast:
        tmax = _to_float(entry.get("temperature_max"))
        tmin = _to_float(entry.get("temperature_min"))
        result = {
            "date": str(entry.get("forecast_date") or entry.get("date") or ""),
            "temperature_max": tmax, "temperature_min": tmin,
            "humidity": _to_float(entry.get("humidity")),
            "base_level": None, "level": None, "label": "风险暂不可判定",
            "minimum_level": None, "maximum_level": None,
            "hot_night": None, "hot_day_run": None, "escalated": False,
            "history_uncertain": False, "reasons": [],
        }
        if (tmax is None or tmin is None or not -65 <= tmin <= tmax <= 65
                or threshold is None or not -65 <= threshold <= 65):
            bounds = _advance_run(bounds, None)
            result["reasons"] = ["预报温度或分档阈值不完整或无效"]
            results.append(result)
            continue
        bounds = _advance_run(bounds, tmax >= HOT_DAY_C)
        base = base_hazard_level(tmax)
        high_minimum = tmin >= threshold
        lo, hi = (min(base + 1, 4) if base > 0 and (high_minimum or run >= HEATWAVE_MIN_DAYS)
                  else base for run in bounds)
        reasons = []
        if base > 0:
            reasons.append(f"最高气温 {tmax} °C")
        if high_minimum and base > 0:
            reasons.append(f"日最低温 {tmin} °C ≥ {threshold} °C")
        if bounds[0] >= HEATWAVE_MIN_DAYS:
            reasons.append(f"已观测或预报至少连续 {bounds[0]} 天最高温 ≥ 35 °C")
        if lo != hi:
            reasons.append(f"前期高温记录不足，可能为 {lo}–{hi} 级，暂不列巡访顺序")
        else:
            result.update(level=lo, label=HAZARD_LEVELS[lo]["label"], escalated=lo > base)
        result.update(base_level=base, minimum_level=lo, maximum_level=hi,
                      history_uncertain=lo != hi, hot_night=high_minimum,
                      hot_day_run=bounds[0] if bounds[0] == bounds[1] else None,
                      reasons=reasons)
        results.append(result)
    return results


def combine_daily_level(hazard_level: int | None, static_level: int | None) -> int | None:
    """逐日风险矩阵：危险等级 × 静态风险等级。"""
    if hazard_level is None:
        return None
    if not hazard_level:
        return 0
    if static_level is None:
        adjust = 0
    elif static_level <= 1:
        adjust = -1
    elif static_level == 2:
        adjust = 0
    else:
        adjust = 1
    return max(1, min(4, hazard_level + adjust))


def static_asset_path(filename: str) -> Path:
    return PROJECT_ROOT / "static" / filename


@lru_cache(maxsize=4)
def _load_workbench(mtime: float) -> dict[str, Any]:
    return json.loads(static_asset_path(WORKBENCH_FILENAME).read_text(encoding="utf-8"))


def load_workbench() -> dict[str, Any]:
    path = static_asset_path(WORKBENCH_FILENAME)
    return _load_workbench(path.stat().st_mtime)


@lru_cache(maxsize=4)
def _cell_centers(mtime: float) -> dict[str, Any]:
    collection = json.loads(static_asset_path(CELLS_GEOJSON_FILENAME).read_text(encoding="utf-8"))
    centers = {}
    for feature in collection["features"]:
        props = feature["properties"]
        if props.get("feature_type") == "modis_cell":
            centers[props["cell_id"]] = (props["center_lon_wgs84"], props["center_lat_wgs84"])
    return centers


def cell_centers() -> dict[str, Any]:
    path = static_asset_path(CELLS_GEOJSON_FILENAME)
    return _cell_centers(path.stat().st_mtime)


def _ring_relation(lon, lat, ring):
    """返回点与环的位置：边界为 0，内部为 1，外部为 -1。"""
    inside = False
    for start, end in zip(ring, ring[1:] + ring[:1]):
        ax, ay = start[:2]
        bx, by = end[:2]
        cross = (lon - ax) * (by - ay) - (lat - ay) * (bx - ax)
        if abs(cross) <= 1e-12 and min(ax, bx) - 1e-10 <= lon <= max(ax, bx) + 1e-10 and min(ay, by) - 1e-10 <= lat <= max(ay, by) + 1e-10:
            return 0
        if (ay > lat) != (by > lat) and lon < (bx - ax) * (lat - ay) / (by - ay) + ax:
            inside = not inside
    return 1 if inside else -1


def _geometry_covers(lon, lat, geometry):
    """多边形包含边界，排除孔洞内部；同时支持 MultiPolygon。"""
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    for polygon in polygons:
        if _ring_relation(lon, lat, polygon[0]) >= 0 and not any(
            _ring_relation(lon, lat, hole) > 0 for hole in polygon[1:]
        ):
            return True
    return False


@lru_cache(maxsize=2)
def _study_boundary(mtime):
    collection = json.loads(static_asset_path(CELLS_GEOJSON_FILENAME).read_text(encoding="utf-8"))
    boundaries = [f["geometry"] for f in collection["features"]
                  if f["properties"].get("feature_type") == "study_boundary"]
    if len(boundaries) == 1 and boundaries[0].get("type") in ("Polygon", "MultiPolygon"):
        return boundaries[0]
    return None


def county_contains(lon, lat):
    """县级天气请求点必须位于发布地图的研究范围内。"""
    path = static_asset_path(CELLS_GEOJSON_FILENAME)
    boundary = _study_boundary(path.stat().st_mtime_ns)
    return bool(boundary and _geometry_covers(lon, lat, boundary))


@lru_cache(maxsize=4)
def _cell_polygons(mtime):
    collection = json.loads(static_asset_path(CELLS_GEOJSON_FILENAME).read_text(encoding="utf-8"))
    cells = []
    for feature in collection["features"]:
        if feature["properties"].get("feature_type") != "modis_cell":
            continue
        geometry = feature["geometry"]
        polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
        points = [point for polygon in polygons for point in polygon[0]]
        bounds = (min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))
        cells.append((feature["properties"]["cell_id"], bounds, geometry))
    return sorted(cells, key=lambda cell: cell[0])


def locate_cell(lon: float, lat: float) -> str | None:
    """按发布网格实际多边形落格；共边点取字典序首格，范围外返回空。"""
    path = static_asset_path(CELLS_GEOJSON_FILENAME)
    for cell_id, (west, south, east, north), geometry in _cell_polygons(path.stat().st_mtime):
        if west - 1e-10 <= lon <= east + 1e-10 and south - 1e-10 <= lat <= north + 1e-10 and _geometry_covers(lon, lat, geometry):
            return cell_id
    return None


def locate_township(lon, lat, townships):
    """村乡镇按村点落界；边界按名称确定，缝隙不猜测行政归属。"""
    for feature in sorted(townships, key=lambda item: item["properties"]["name_zh"]):
        if _geometry_covers(lon, lat, feature["geometry"]):
            return feature["properties"]["name_zh"]
    return None


def village_points(coords_gcj: dict[str, Any]) -> list[dict[str, Any]]:
    """把站内村坐标换算为 WGS84，只挂接对应网格的资料。"""
    from services.heat_risk_poi_service import stable_legacy_id

    workbench = load_workbench()
    fields = workbench["cells"]
    index = {cell_id: i for i, cell_id in enumerate(fields["cell_id"])}
    townships = workbench["townships"]["features"]
    villages = []
    for name, coords in (coords_gcj or {}).items():
        if not coords or len(coords) != 2:
            continue
        # 先统一到发给页面的坐标精度，服务端与客户端按同一个点落格。
        lon, lat = (round(v, 6) for v in gcj02_to_wgs84(float(coords[0]), float(coords[1])))
        cell_id = locate_cell(lon, lat)
        i = index.get(cell_id) if cell_id else None
        villages.append({
            "id": stable_legacy_id(name),
            "name": name,
            "lon_wgs84": lon,
            "lat_wgs84": lat,
            "coordinate_source": "站内高德坐标（GCJ-02）换算",
            "coordinate_system": "WGS84",
            "coordinate_precision": "approximate",
            "source_url": None,
            "source_label": "站内原有村点",
            "verification_status": "pending",
            "settlement_level": "unknown",
            "cell_id": cell_id,
            "township": locate_township(lon, lat, townships),
            "static_score": fields["score"][i] if i is not None else None,
            "static_level": fields["level"][i] if i is not None else None,
            "risk_data_status": "available" if i is not None and fields["level"][i] is not None else "no_grid_data",
            "hotspot": fields["gi_bin"][i] if i is not None else 0,
            "facility_km": fields["facility_km"][i] if i is not None else None,
            # 同名档案可能只统计就诊记录，暂不推断村级常住人口与年龄结构。
            "population": None,
            "elderly_ratio": None,
        })
    return villages


def rank_villages(villages: list[dict[str, Any]], day: dict[str, Any] | None, limit: int = 5) -> list[dict[str, Any]]:
    """按当日等级、静态分列出巡访参考。同分按名称与编号稳定列示。"""
    from services.heat_risk_poi_service import priority_exclusion_reason

    hazard = day.get("level") if day else None
    if type(hazard) is not int or not 0 <= hazard <= 4:
        return []
    ranked = []
    for village in villages:
        if (village.get("priority_eligible") is not True or village.get("priority_exclusion_reason")
                or priority_exclusion_reason(village)):
            continue
        level, score = village.get("static_level"), village.get("static_score")
        if (type(level) is not int or not 0 <= level <= 4
                or type(score) not in (float, int) or not 0 <= score <= 100
                or level != sum(score >= cut for cut in LEVEL_BREAKS)):
            continue
        daily = combine_daily_level(hazard, level)
        reasons = [f"静态风险分 {score:.1f}"]
        if village.get("hotspot", 0) > 0:
            reasons.append("位于统计显著热点")
        if village.get("facility_km") is not None and village["facility_km"] >= 3:
            reasons.append(f"距可达性参考点 {village['facility_km']:.1f} km")
        ranked.append({**village, "daily_level": daily, "reasons": reasons,
                       "population": None, "elderly_ratio": None, "elderly_estimate": None})
    ranked.sort(key=lambda v: (
        -v["daily_level"],
        -v["static_score"],
        v["name"], v.get("id", ""),
    ))
    return ranked[:limit] if limit else ranked


def build_daily_payload(forecast: list[dict[str, Any]], prior_hot_days: HotHistory, villages, cooling, source: str,
                        status: str = "ok", notice: str = ""):
    from core.time_utils import utcnow
    from services.heat_risk_workbench_forecast import UNAVAILABLE, receipt_for_response

    workbench = load_workbench()
    threshold = workbench["metadata"]["daily"]["hot_night_tmin_c"]
    # 空间资料加载可能跨过缓存到期时间或本地午夜。
    now = utcnow()
    receipt = receipt_for_response(forecast, status, source, now)
    if receipt is None:
        forecast = []
        status, source, notice = UNAVAILABLE
    days = classify_daily_hazard(forecast, threshold, prior_hot_days)
    priority = []
    for day in days:
        ranked = rank_villages(villages, day, limit=0)
        priority.append({"date": day["date"], "villages": ranked[:5],
                         "village_ids": [v["id"] for v in ranked if v.get("id")]})
    return {
        "generated_at_utc": now.isoformat(),
        "forecast_receipt": receipt,
        "forecast_source": source,
        "forecast_status": status,
        "forecast_notice": notice,
        "hot_night_tmin_c": threshold,
        "days": days,
        "villages": villages,
        "priority": priority,
        "cooling_resources": cooling,
        # 早期静态文件保留用于复核当时版本，行动建议由本次响应统一提供。
        "action_cards": ACTION_CARDS,
    }


def _cooling_points(rows) -> list[dict[str, Any]]:
    from services.heat_risk_poi_service import cooling_row_points

    return cooling_row_points(rows)


def daily_payload_for_request():
    """读取预报、村点与避暑点，返回逐日工作台数据。"""
    from flask import current_app

    from core.db_models import CoolingResource
    from core.weather import _weather_cache_location
    from services.heat_risk_workbench_forecast import get_workbench_forecast
    from services.heat_risk_poi_service import build_poi_payload

    location = _weather_cache_location(current_app.config.get("HEAT_WORKBENCH_LOCATION") or "都昌")
    forecast, status, source, notice = get_workbench_forecast(location)
    # 旧天气表没有观测来源标记，不能证明昨日、前日为实测值。
    prior = None
    try:
        cooling_rows = CoolingResource.query.filter_by(is_active=True).all()
    except Exception:
        cooling_rows = []
    villages = village_points(current_app.config.get("COMMUNITY_COORDS_GCJ") or {})
    points = build_poi_payload(villages, cooling_rows)
    payload = build_daily_payload(forecast, prior, points["villages"], points["cooling_resources"], source, status, notice)
    payload.update(points)
    return payload


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

def _versioned_static(filename: str) -> str:
    from flask import url_for

    try:
        version = int(static_asset_path(filename).stat().st_mtime)
    except OSError:
        return url_for("static", filename=filename)
    return url_for("static", filename=filename, v=version)


def gis_ui_mode(request_args, config) -> str:
    """回滚开关：HEAT_EXPOSURE_GIS_UI=legacy 或 ?ui=legacy 显示旧版页面。"""
    requested = (request_args.get("ui") or "").strip().lower()
    if requested in {"legacy", "workbench"}:
        return requested
    configured = str(config.get("HEAT_EXPOSURE_GIS_UI") or "workbench").strip().lower()
    return configured if configured in {"legacy", "workbench"} else "workbench"


def render_heat_risk_workbench():
    from flask import current_app, render_template, url_for

    from services.heat_exposure_gis_service import DEFAULT_CELL_ID

    return render_template(
        "heat_risk_workbench.html",
        gis_data_url=_versioned_static(CELLS_GEOJSON_FILENAME),
        workbench_data_url=_versioned_static(WORKBENCH_FILENAME),
        workbench_js_url=_versioned_static("js/heat-risk-workbench.js"),
        comparison_data_url=_versioned_static("data/gis/duchang_heat_comparison.json"),
        comparison_js_url=_versioned_static("js/heat-risk-comparison.js"),
        workbench_css_url=_versioned_static("css/heat-risk-workbench.css"),
        daily_url=url_for("user.heat_exposure_gis_daily"),
        default_cell_id=DEFAULT_CELL_ID,
        tianditu_key=current_app.config.get("TIANDITU_TK") or "",
        legacy_url=url_for("user.heat_exposure_gis", ui="legacy"),
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="构建都昌县热风险医生工作台数据")
    subparsers = parser.add_subparsers(dest="command", required=True)
    build = subparsers.add_parser("build", help="生成工作台 JSON")
    build.add_argument("--cells", type=Path, default=static_asset_path(CELLS_GEOJSON_FILENAME))
    build.add_argument("--townships", type=Path, default=TOWNSHIPS_SOURCE_PATH)
    build.add_argument("--climate", type=Path, default=CLIMATE_SOURCE_PATH)
    build.add_argument("--output", type=Path, default=static_asset_path(WORKBENCH_FILENAME))
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    if args.command == "build":
        payload = build_workbench_data(args.cells, args.townships, args.climate, args.output)
        print(json.dumps({"output": str(args.output), **payload["metadata"]["counts"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()

"""从已校验的公开汇总重建历史地图。全程离线，研究代理与道路网络分开。"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

if TYPE_CHECKING:
    import networkx as nx

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_GEOJSON_PATH = PROJECT_ROOT / "static/data/gis/duchang_heat_exposure_cells.geojson"
DEFAULT_FACILITIES_OUT = PROJECT_ROOT / "static/data/gis/duchang_public_facilities.json"
DEFAULT_EVIDENCE_OUT = PROJECT_ROOT / "static/data/gis/duchang_spatial_fusion_evidence.json"

MODIS_SPHERE_RADIUS_M = 6_371_007.181
SHORELINE_WATER_THRESHOLD_PCT = 20.0
OPEN_WATER_BARRIER_PCT = 50.0
E2SFCA_CATCHMENT_DRIVE_MIN = 45.0
E2SFCA_EXTENDED_DRIVE_MIN = 60.0

# 仅保留非城市占位条目外的 16 个都昌县社区/村庄名
NON_VILLAGE_KEYS = frozenset({
    "其他村庄", "都昌", "都昌县", "九江", "九江市", "南昌", "南昌市",
    "北京", "北京市", "上海", "上海市", "广州", "深圳",
})

# 旧供需代理的比较范围。主评分和路程图都不使用它作为人口量。
EXTERNAL_GOALPOSTS = {"e2sfca_per_1k_proxy": {"low": 0., "high": 0.40}}
INPUT_SHA = "030184e846a496419bfcc29148735f01de286853d53741c1e0fd14c82eb454ed"
FACILITY_SHA = "b2d3d32a0cfc90c1bfe7475392672525175aa16b058d161dc3bfc51077bb7ba4"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _canonical_payload_sha256(payload: Mapping[str, Any]) -> str:
    """对去除完整性校验节点后的核心结构做规范 JSON 序列化哈希，消除自循环。"""
    clean = {k: v for k, v in payload.items() if k != "integrity"}
    encoded = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(encoded)


def _great_circle_km(lon_a: float, lat_a: float, lon_b: float, lat_b: float) -> float:
    """按 MODIS 球体半径计算两点间大圆距离（km）。"""
    la1, lo1, la2, lo2 = map(math.radians, (lat_a, lon_a, lat_b, lon_b))
    dlat = la2 - la1
    dlon = lo2 - lo1
    hav = math.sin(dlat / 2.0) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlon / 2.0) ** 2
    return (2.0 * MODIS_SPHERE_RADIUS_M * math.asin(min(1.0, math.sqrt(hav)))) / 1000.0


def _goalpost_normalize(value: float, low: float, high: float, *, invert: bool = False) -> float:
    """外部固定目标柱归一化到 [0, 100]。"""
    if high <= low:
        raise ValueError("目标柱上界必须大于下界")
    scaled = (float(value) - low) / (high - low) * 100.0
    clipped = max(0.0, min(100.0, scaled))
    return 100.0 - clipped if invert else clipped


def _build_road_proxy_graph(
    cells: Sequence[Mapping[str, Any]],
) -> tuple[nx.DiGraph, dict[str, dict[str, Any]], set[str]]:
    """仅作格心研究对照。水面占比达到一半的格子留待核查，不借相邻格接驳。"""
    import networkx as nx

    if not cells:
        raise ValueError("缺少原生网格")
    cell_by_rc: dict[tuple[int, int], Mapping[str, Any]] = {}
    cell_by_id: dict[str, dict[str, Any]] = {}
    for cell in cells:
        props = dict(cell["properties"])
        rc = (props["modis_row_0based"], props["modis_col_0based"])
        if any(type(x) is not int or x < 0 for x in rc):
            raise ValueError("原生行列应为非负整数")
        if rc in cell_by_rc or not cell["cell_id"] or cell["cell_id"] in cell_by_id:
            raise ValueError("格号或原生行列重复")
        for key in ("center_lon_wgs84", "center_lat_wgs84", "built_up_pct", "permanent_water_pct", "mean_elevation_m"):
            value = props[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("网格参数缺失或非有限数")
        if not (-180 <= props["center_lon_wgs84"] <= 180 and -90 <= props["center_lat_wgs84"] <= 90):
            raise ValueError("格心经纬度越界")
        if not (0 <= props["permanent_water_pct"] <= 100 and 0 <= props["built_up_pct"] <= 100):
            raise ValueError("网格覆盖比例越界")
        cell_by_rc[rc] = cell
        cell_by_id[cell["cell_id"]] = props

    graph = nx.DiGraph(water_review_pct=50.0)
    # 固定行列与邻居顺序，让相同成本的最短路也不依赖输入的遍历次序。
    cell_by_rc = dict(sorted(cell_by_rc.items()))
    for (row, col), cell in cell_by_rc.items():
        props = cell["properties"]
        if props["permanent_water_pct"] < graph.graph["water_review_pct"]:
            graph.add_node(
                cell["cell_id"],
                row=row,
                col=col,
                lon=float(props["center_lon_wgs84"]),
                lat=float(props["center_lat_wgs84"]),
                built_up_pct=float(props["built_up_pct"]),
                water_pct=float(props["permanent_water_pct"]),
                elev_m=float(props["mean_elevation_m"]),
            )

    for (row, col), cell in cell_by_rc.items():
        u_id = cell["cell_id"]
        if u_id not in graph:
            continue
        u_props = cell["properties"]
        u_lon = float(u_props["center_lon_wgs84"])
        u_lat = float(u_props["center_lat_wgs84"])
        u_elev = float(u_props["mean_elevation_m"])
        u_built = float(u_props["built_up_pct"])
        u_water = float(u_props["permanent_water_pct"])

        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if dr == 0 and dc == 0:
                    continue
                nb = cell_by_rc.get((row + dr, col + dc))
                if nb is None:
                    continue
                v_id = nb["cell_id"]
                if v_id not in graph or graph.has_edge(u_id, v_id):
                    continue
                v_props = nb["properties"]
                v_lon = float(v_props["center_lon_wgs84"])
                v_lat = float(v_props["center_lat_wgs84"])
                v_elev = float(v_props["mean_elevation_m"])
                v_built = float(v_props["built_up_pct"])
                v_water = float(v_props["permanent_water_pct"])

                dist_km = _great_circle_km(u_lon, u_lat, v_lon, v_lat)
                if dist_km <= 0.0:
                    raise ValueError("相邻网格中心重合")
                dist_m = dist_km * 1000.0
                slope = abs(v_elev - u_elev) / dist_m
                built_mean = 0.5 * (u_built + v_built)
                water_mean = 0.5 * (u_water + v_water)

                # 车行速度：乡村基准 22 km/h，随建成区路网密度提升至 40 km/h，受坡度与湿地堤道折减
                drive_base_kmh = 22.0 + 18.0 * min(1.0, max(0.0, built_mean / 50.0))
                drive_kmh = drive_base_kmh / ((1.0 + 4.0 * slope) * (1.0 + 0.8 * (water_mean / 100.0)))
                drive_min = (dist_km / max(drive_kmh, 5.0)) * 60.0

                # 电动车速度：16~22 km/h，受坡度与湿地区折减
                ebike_base_kmh = 16.0 + 6.0 * min(1.0, max(0.0, built_mean / 50.0))
                ebike_kmh = ebike_base_kmh / ((1.0 + 3.5 * slope) * (1.0 + 0.7 * (water_mean / 100.0)))
                ebike_min = (dist_km / max(ebike_kmh, 4.0)) * 60.0

                # 步行速度：Tobler (1993) 徒步公式 W = 6 * exp(-3.5 * |slope + 0.05|)，叠加水域堤道系数
                signed_slope = (v_elev - u_elev) / dist_m
                walk_kmh = 6.0 * math.exp(-3.5 * abs(signed_slope + 0.05)) / (1.0 + 0.6 * (water_mean / 100.0))
                walk_min = (dist_km / max(walk_kmh, 1.0)) * 60.0

                graph.add_edge(
                    u_id,
                    v_id,
                    dist_km=dist_km,
                    drive_min=drive_min,
                    ebike_min=ebike_min,
                    walk_min=walk_min,
                    slope=slope,
                    signed_slope=signed_slope,
                )

    # 主连通片只用来描述图规模。次连通片若含有目标，也按原有边计算。
    components = nx.weakly_connected_components(graph)
    main_component = min(components, key=lambda part: (-len(part), min(part)), default=set())
    return graph, dict(sorted(cell_by_id.items())), main_component


def _gaussian_decay(travel_min: float, threshold_min: float) -> float:
    """E2SFCA 连续高斯衰减函数，在 threshold_min 处平滑归零。"""
    if travel_min > threshold_min:
        return 0.0
    if travel_min <= 0.0:
        return 1.0
    numerator = math.exp(-0.5 * (travel_min / threshold_min) ** 2) - math.exp(-0.5)
    denominator = 1.0 - math.exp(-0.5)
    return max(0.0, numerator / denominator)


def _compute_network_metrics_and_e2sfca(
    cells: Sequence[Mapping[str, Any]],
    facilities: Sequence[Mapping[str, Any]],
    graph: nx.DiGraph,
    cell_by_id: Mapping[str, Mapping[str, Any]],
    main_component: set[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """按起点到目标的方向，对三种出行模式分别求最小成本，供旧图研究对照。"""
    import networkx as nx

    if not graph.is_directed() or graph.is_multigraph():
        raise ValueError("需要保留双向成本差的有向图")
    cells = sorted(cells, key=lambda cell: cell["cell_id"])
    facilities = sorted(facilities, key=lambda fac: fac["id"])
    if not facilities or len({fac["id"] for fac in facilities}) != len(facilities):
        raise ValueError("参考点缺失或编号重复")
    if (
        not cells or len(cells) != len(cell_by_id)
        or {c["cell_id"] for c in cells} != set(cell_by_id)
        or any(c["properties"] != cell_by_id[c["cell_id"]] for c in cells)
        or any(type(c["properties"].get("positive_population_support")) is not bool for c in cells)
    ):
        raise ValueError("网格与构图资料不匹配")
    if any(cid not in cell_by_id or cell_by_id[cid]["permanent_water_pct"] >= 50 for cid in graph):
        raise ValueError("有向图包含无法核查的网格")
    for _, _, data in graph.edges(data=True):
        for key in ("drive_min", "ebike_min", "walk_min", "dist_km"):
            cost = data.get(key)
            if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost <= 0:
                raise ValueError("路段成本缺失或非法")

    # 反向展开，确保所算方向是居民参考格到设施，而非设施到居民参考格。
    reverse = graph.reverse(copy=False)
    by_facility = {}
    for fac in facilities:
        target = fac["cell_id"]
        capacity = fac["capacity_weight"]
        if target not in graph:
            raise ValueError(f"参考格 {target} 没有可核查的陆地连接")
        if (
            isinstance(capacity, bool) or not isinstance(capacity, (int, float))
            or not math.isfinite(capacity) or capacity <= 0
        ):
            raise ValueError("参考点供给权重无效")
        drive, routes = nx.single_source_dijkstra(reverse, target, weight="drive_min")
        ebike = nx.single_source_dijkstra_path_length(reverse, target, weight="ebike_min")
        walk = nx.single_source_dijkstra_path_length(reverse, target, weight="walk_min")
        # 路上距离沿车行最短时间路径统计。电动车和步行时间取各自最短路径。
        by_facility[fac["id"]] = {
            key: {
                "drive": float(drive[key]),
                "ebike": float(ebike[key]),
                "walk": float(walk[key]),
                "dist": math.fsum(graph[v][u]["dist_km"] for u, v in zip(route, route[1:])),
            }
            for key, route in routes.items()
        }

    def euclidean(key: str, fac: Mapping[str, Any]) -> float:
        start = cell_by_id[key]
        dest = cell_by_id[fac["cell_id"]]
        return _great_circle_km(
            start["center_lon_wgs84"], start["center_lat_wgs84"],
            dest["center_lon_wgs84"], dest["center_lat_wgs84"],
        )

    raw_access: dict[str, dict[str, Any]] = {}
    for cell in cells:
        cid = cell["cell_id"]
        props = cell["properties"]
        review = props["permanent_water_pct"] >= 50
        choices = [fac for fac in facilities if cid in by_facility[fac["id"]]]
        entry: dict[str, Any] = {
            "reachable": bool(choices),
            "access_mode": "water_review" if review else "proxy_disconnected",
            "nearest_facility_id": None,
            "nearest_facility_name": None,
            "nearest_facility_drive_min": None,
            "nearest_facility_ebike_min": None,
            "nearest_facility_walk_min": None,
            "network_distance_km": None,
            "euclidean_distance_km": None,
            "detour_ratio": None,
            "facility_drive_times": {f["id"]: by_facility[f["id"]][cid]["drive"] for f in choices},
            "fastest_by_mode": {},
            "population_density_proxy": None,
            "e2sfca_raw": None,
            "e2sfca_score": None,
        }
        raw_access[cid] = entry
        if not choices:
            if not review:
                entry["euclidean_distance_km"] = round(min(euclidean(cid, f) for f in facilities), 4)
            continue

        # 三个方式可以选到不同目标。原字段仍统一描述车行首选，避免在同一张卡上混用终点。
        for mode in ("drive", "ebike", "walk"):
            best = min(choices, key=lambda f: (by_facility[f["id"]][cid][mode], f["id"]))
            entry["fastest_by_mode"][mode] = {
                "facility_id": best["id"],
                "facility_name": best["name"],
                "minutes": round(by_facility[best["id"]][cid][mode], 3),
            }
        winner = entry["fastest_by_mode"]["drive"]
        fac = next(f for f in choices if f["id"] == winner["facility_id"])
        minutes = by_facility[fac["id"]][cid]
        straight = euclidean(cid, fac)
        entry.update(
            access_mode="direct_land_road_proxy",
            nearest_facility_id=fac["id"],
            nearest_facility_name=fac["name"],
            nearest_facility_drive_min=round(minutes["drive"], 3),
            nearest_facility_ebike_min=round(minutes["ebike"], 3),
            nearest_facility_walk_min=round(minutes["walk"], 3),
            network_distance_km=round(minutes["dist"], 4),
            euclidean_distance_km=round(straight, 4),
            detour_ratio=round(max(1.0, minutes["dist"] / straight), 4) if straight else 1.0,
        )
        if props["positive_population_support"]:
            built = _goalpost_normalize(math.log1p(props["built_up_pct"]), 0.0, math.log1p(95.0))
            proximity = _goalpost_normalize(minutes["drive"], 0.0, 45.0, invert=True)
            entry["population_density_proxy"] = round(0.75 * built + 0.25 * proximity, 4)

    # 仅在可核查的正人口低水格上比较。供给和需求都是历史代理，不代表容量或实时接诊。
    def decay(record: Mapping[str, Any], fid: str) -> float:
        t = record["facility_drive_times"].get(fid)
        return _gaussian_decay(t, E2SFCA_EXTENDED_DRIVE_MIN) if t is not None else 0.0

    scored = [record for record in raw_access.values() if record["population_density_proxy"] is not None]
    supply_ratios: dict[str, float | None] = {}
    for fac in facilities:
        fid = fac["id"]
        demand = math.fsum(r["population_density_proxy"] * decay(r, fid) for r in scored)
        supply_ratios[fid] = float(fac["capacity_weight"]) / demand if demand > 0 else None

    for record in scored:
        if any(v is None and decay(record, fid) > 0 for fid, v in supply_ratios.items()):
            continue
        score = 1000.0 * math.fsum(
            v * decay(record, fid) for fid, v in supply_ratios.items() if v is not None
        )
        record["e2sfca_raw"] = round(score, 6)
        goal = EXTERNAL_GOALPOSTS["e2sfca_per_1k_proxy"]
        record["e2sfca_score"] = round(_goalpost_normalize(score, goal["low"], goal["high"]), 4)


    # 汇总路网统计信息
    pos_reach = [
        raw_access[c["cell_id"]]
        for c in cells
        if c["properties"].get("positive_population_support") and raw_access[c["cell_id"]]["reachable"]
    ]
    detours = [item["detour_ratio"] for item in pos_reach if item["detour_ratio"] is not None]
    drives = [item["nearest_facility_drive_min"] for item in pos_reach if item["nearest_facility_drive_min"] is not None]
    e2_scores = [item["e2sfca_score"] for item in pos_reach if item["e2sfca_score"] is not None]

    summary = {
        "graph_land_nodes": graph.number_of_nodes(),
        "graph_edges": graph.number_of_edges(),
        "graph_directed": True,
        "reference_only": True,
        "water_review_pct": 50.0,
        "main_connected_component_nodes": len(main_component),
        "positive_population_cells_total": sum(1 for c in cells if c["properties"].get("positive_population_support")),
        "positive_population_cells_reachable": len(pos_reach),
        "positive_population_cells_water_isolated": sum(
            1 for c in cells
            if c["properties"]["positive_population_support"] and c["properties"]["permanent_water_pct"] >= 50
        ),
        "positive_population_cells_disconnected": sum(
            1 for c in cells
            if c["properties"]["positive_population_support"] and c["properties"]["permanent_water_pct"] < 50
            and not raw_access[c["cell_id"]]["reachable"]
        ),
        "detour_ratio_mean": round(float(np.mean(detours)), 4) if detours else None,
        "detour_ratio_median": round(float(np.median(detours)), 4) if detours else None,
        "detour_ratio_p95": round(float(np.percentile(detours, 95)), 4) if detours else None,
        "detour_ratio_max": round(float(np.max(detours)), 4) if detours else None,
        "drive_min_mean": round(float(np.mean(drives)), 3) if drives else None,
        "drive_min_median": round(float(np.median(drives)), 3) if drives else None,
        "drive_min_p95": round(float(np.percentile(drives, 95)), 3) if drives else None,
        "drive_min_max": round(float(np.max(drives)), 3) if drives else None,
        "e2sfca_score_mean": round(float(np.mean(e2_scores)), 3) if e2_scores else None,
        "e2sfca_score_median": round(float(np.median(e2_scores)), 3) if e2_scores else None,
        "e2sfca_supply_demand_ratios": {
            k: round(v, 8) if v is not None else None for k, v in supply_ratios.items()
        },
    }
    return raw_access, summary


def _fit_water_lst_model(cells: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """只为水面混合敏感性对照拟合斜率，不进默认评分。"""
    pos = [c["properties"] for c in cells if c["properties"].get("positive_population_support")]
    water = np.array([float(p["permanent_water_pct"]) for p in pos], dtype=float)
    lst = np.array([float(p["q3_lst_c_mean"]) for p in pos], dtype=float)
    built = np.array([float(p["built_up_pct"]) for p in pos], dtype=float)
    tree = np.array([float(p["tree_cover_pct"]) for p in pos], dtype=float)
    elev = np.array([float(p["mean_elevation_m"]) for p in pos], dtype=float)

    slope, intercept = np.polyfit(water, lst, 1)
    pred = intercept + slope * water
    resid = lst - pred
    ss_res = float(np.sum(resid ** 2))
    ss_tot = float(np.sum((lst - np.mean(lst)) ** 2))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0

    # 多元控制诊断斜率（仅作辅助敏感性披露，单变量试算保留截距）
    design = np.column_stack([np.ones(len(pos)), water, built, tree, elev])
    beta_multi, *_ = np.linalg.lstsq(design, lst, rcond=None)

    shore_mask = water >= SHORELINE_WATER_THRESHOLD_PCT
    inland_mask = water < 5.0
    adjusted = lst - float(slope) * water

    return {
        "formula": "lst_water_adjusted_c = q3_lst_c_mean - slope_water * permanent_water_pct",
        "fit_sample_size": len(pos),
        "intercept_c": round(float(intercept), 6),
        "slope_c_per_water_pct": round(float(slope), 6),
        "r_squared": round(float(r2), 6),
        "multivariate_controlled_water_slope_diagnostic": round(float(beta_multi[1]), 6),
        "shoreline_threshold_pct": SHORELINE_WATER_THRESHOLD_PCT,
        "shoreline_cell_count": int(np.sum(shore_mask)),
        "shoreline_raw_lst_mean_c": round(float(np.mean(lst[shore_mask])), 4),
        "shoreline_adjusted_lst_mean_c": round(float(np.mean(adjusted[shore_mask])), 4),
        "shoreline_mean_bias_restored_c": round(float(np.mean(adjusted[shore_mask] - lst[shore_mask])), 4),
        "shoreline_p95_bias_restored_c": round(float(np.percentile(adjusted[shore_mask] - lst[shore_mask], 95)), 4),
        "inland_lt5pct_raw_lst_mean_c": round(float(np.mean(lst[inland_mask])), 4),
        "raw_inland_minus_shoreline_gap_c": round(float(np.mean(lst[inland_mask]) - np.mean(lst[shore_mask])), 4),
        "adjusted_inland_minus_shoreline_gap_c": round(
            float(np.mean(adjusted[inland_mask]) - np.mean(adjusted[shore_mask])), 4
        ),
    }


def _evaluate_city_location_villages(
    cells: Sequence[Mapping[str, Any]],
    cell_record_by_id: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """对 config.py CITY_LOCATION_MAP 中的 16 个都昌县社区/村庄做原生 Polygon 包含匹配与双轴排序。"""
    village_rows: list[dict[str, Any]] = []
    from config import CITY_LOCATION_MAP
    from services.community_vulnerability_evidence import _containing_cells, _parse_wgs84_location

    for name, raw_loc in CITY_LOCATION_MAP.items():
        if name in NON_VILLAGE_KEYS:
            continue
        point = _parse_wgs84_location(raw_loc)
        if point is None:
            continue
        matches = _containing_cells(point, cells)
        if len(matches) != 1:
            raise ValueError(f"村庄 {name} 未能唯一落入原生 MODIS 网格: matches={len(matches)}")
        cid = matches[0]["cell_id"]
        rec = cell_record_by_id[cid]
        village_rows.append({"community": name, "cell_id": cid,
                             "geometry_match": "native_modis_polygon_contains_wgs84_point",
                             **{key: rec.get(key) for key in (
                                 "poyang_shoreline_flag", "q3_lst_c_mean", "lst_water_adjusted_c",
                                 "age65_share_pct", "built_up_pct", "tree_cover_pct", "population_density_proxy",
                                 "nearest_facility_id", "nearest_facility_name", "nearest_facility_drive_min",
                                 "nearest_facility_ebike_min", "nearest_facility_walk_min", "network_distance_km",
                                 "euclidean_distance_km", "detour_ratio", "e2sfca_score", "hvi_intensity_score",
                                 "risk_burden_score", "night_lst_c", "night_dates", "amount01",
                                 "population_source", "comparison_status", "access_mode", "reachable")}})

    # 以同格同名次为准，未入模点不赋零分。
    if len(village_rows) != 16:
        raise ValueError("参考区域名单变更，需复核")
    for prefix in ("hvi_intensity", "risk_burden"):
        key = prefix + "_score"
        vals = sorted({row[key] for row in village_rows if row[key] is not None}, reverse=True)
        for row in village_rows:
            row[prefix + "_rank_within_16"] = vals.index(row[key]) + 1 if row[key] is not None else None
    return village_rows


def build_spatial_evidence(geojson_path=DEFAULT_GEOJSON_PATH, facilities_path=DEFAULT_FACILITIES_OUT):
    """固定三份输入。额外的 OSM 同院往返图层独立验证，缺失不会改变主图分母。"""
    from scripts.gis import aging_grid as grid
    from services.community_vulnerability_evidence import _validate_cells

    collection = json.loads(grid.verified(geojson_path, grid.SOURCE_HASH["grid"]))
    facilities = json.loads(grid.verified(facilities_path, FACILITY_SHA))["facilities"]
    frozen = json.loads(grid.verified(grid.INPUT, INPUT_SHA))
    cells = _validate_cells(collection)
    access, network = _compute_network_metrics_and_e2sfca(cells, facilities, *_build_road_proxy_graph(cells))
    properties = {f["cell_id"]: f["properties"] for f in cells}
    results, summary, stability = grid.derive(properties, frozen)
    eligible = [c for c in cells if c["cell_id"] in results]
    water = _fit_water_lst_model(eligible)
    water["used_for_primary"] = False
    water["interpretation"] = "未验证的水面温差试算，不作陆地气温或湖岸校正"
    output = {}
    for key, cell in properties.items():
        st = grid.status(cell)
        is_valid = st == "eligible"
        proxy = access[key]
        trial = cell["q3_lst_c_mean"] - water["slope_c_per_water_pct"] * cell["permanent_water_pct"]
        record = {k: cell[k] for k in ("cell_id", "modis_row_0based", "modis_col_0based", "center_lon_wgs84",
                                        "center_lat_wgs84", "positive_population_support", "q3_lst_c_mean",
                                        "age65_share_pct", "built_up_pct", "tree_cover_pct", "permanent_water_pct",
                                        "mean_elevation_m", "q3_coverage_pct")}
        # 保留供需旧代理用于对照，不混进热环境或估计量。
        record.update({k: v if is_valid else None for k, v in proxy.items() if k not in
                       ("facility_drive_times", "fastest_by_mode", "reachable", "access_mode")})
        record.update(comparison_status=st, pop_count_is_proxy=True, population_source="ASPECT_2020_65plus_band",
                      poyang_shoreline_flag=cell["permanent_water_pct"] >= SHORELINE_WATER_THRESHOLD_PCT,
                      lst_water_adjusted_c=round(trial, 4) if is_valid else None,
                      reachable=proxy["reachable"] if is_valid else None,
                      access_mode=proxy["access_mode"] if is_valid else st,
                      fastest_by_mode=proxy["fastest_by_mode"] if is_valid else {},
                      hvi_intensity_score=None, risk_burden_score=None, hvi_intensity_rank_county=None,
                      risk_burden_rank_county=None)
        for k, v in results.get(key, {}).items():
            record[k] = round(v, 10) if isinstance(v, float) else v
        output[key] = record
    payload = {
        "schema_version": "2.0.0",
        "generated_at_utc": "2026-12-13T04:58:24+00:00",
        "methodology": {"weights": dict(zip(grid.FEATURES, grid.WEIGHTS, strict=True)),
                        "goalposts": grid.ANCHORS, "credits": frozen["credits"],
                        "population": "65 岁及以上模型占比与估计量档分别进入两图。人口密度代理仅留在旧供需对照。",
                        "access": "7 个参考点格心代理仅供方法对照，真实地图道路距离另读有向路网情景。",
                        "note": "历史资料核查，分值不能换算成个人发病概率。"},
        "input_fingerprints": {"duchang_heat_exposure_cells_geojson_sha256": grid.SOURCE_HASH["grid"],
                               "duchang_public_facilities_json_sha256": FACILITY_SHA,
                               "duchang_aging_inputs_sha256": INPUT_SHA},
        "water_lst_correction": water,
        "network_accessibility_summary": network,
        "dual_axis_summary": summary,
        "leave_one_out_rank_stability": stability,
        "city_location_16_villages": _evaluate_city_location_villages(cells, output),
        "cells": list(output.values()),
    }
    payload["integrity"] = {"payload_sha256": _canonical_payload_sha256(payload)}
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="写入一个新文件，默认只对照仓库结果")
    args = parser.parse_args()
    payload = build_spatial_evidence()
    frozen = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if args.output:
        with args.output.open("x", encoding="utf-8") as f:
            f.write(frozen + "\n")
    elif json.loads(DEFAULT_EVIDENCE_OUT.read_bytes()) != payload:
        raise ValueError("复算结果不符")
    print(payload["integrity"]["payload_sha256"], payload["dual_axis_summary"]["overlap"])


if __name__ == "__main__":
    main()

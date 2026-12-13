# -*- coding: utf-8 -*-
"""都昌县 1 km 热暴露 GIS 页面与公开 GeoJSON 构建器。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODIS_RADIUS_M = 6_371_007.181
MODIS_X_ORIGIN_M = 11_119_505.197665
MODIS_Y_ORIGIN_M = 3_335_851.5593
MODIS_PIXEL_WIDTH_M = 926.6254331391661
MODIS_PIXEL_HEIGHT_M = -926.6254331391666
DEFAULT_CELL_ID = "h28v06-r0081-c0156"
PUBLIC_GEOJSON_FILENAME = "data/gis/duchang_heat_exposure_cells.geojson"
SPATIAL_FUSION_FILENAME = "data/gis/duchang_spatial_fusion_evidence.json"
PUBLIC_FACILITIES_FILENAME = "data/gis/duchang_public_facilities.json"
DEFAULT_GEOJSON_PATH = PROJECT_ROOT / "static" / PUBLIC_GEOJSON_FILENAME
DEFAULT_SPATIAL_FUSION_PATH = PROJECT_ROOT / "static" / SPATIAL_FUSION_FILENAME
DEFAULT_PUBLIC_FACILITIES_PATH = PROJECT_ROOT / "static" / PUBLIC_FACILITIES_FILENAME

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PHONE_PII_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_CARD_PII_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_FORBIDDEN_PUBLIC_KEYS = frozenset({
    "patient_name",
    "phone",
    "mobile",
    "id_card",
    "home_address",
    "residential_address",
    "household",
    "household_id",
    "duchang_total_population_2020_estimate",
    "duchang_population_65plus_2020_estimate",
})


class SpatialEvidenceError(ValueError):
    """表示空间融合或公开公共设施证据包未通过完整性或隐私安全校验。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


LAYER_DEFINITIONS = {
    "age65_share_pct": {
        "label": "65 岁及以上人口比例",
        "short_label": "65+ 人口比例",
        "metric_key": "gis_age65_share",
        "details_anchor": "gis-age65-share",
        "unit": "%",
        "digits": 1,
        "definition": "ASPECT 模型化 65 岁及以上人口占模型化总人口的比例，仅在正人口支持网格显示。",
        "source": "ASPECT 2020",
        "palette": ["#edf7f4", "#c9e7df", "#8bcbbf", "#45a59a", "#177a77", "#0b4f5c"],
    },
    "q3_lst_c_mean": {
        "label": "晴空地表温度均值",
        "short_label": "地表温度",
        "metric_key": "gis_lst_mean",
        "details_anchor": "gis-lst-mean",
        "unit": "°C",
        "digits": 1,
        "definition": "2020 至 2024 年夏季 Aqua 白天、Q3 质量口径下的晴空地表温度均值。它不等同于气温或体感温度。",
        "source": "NASA MYD11A1.061",
        "palette": ["#fff7e4", "#fbdca2", "#f4b36c", "#e37a4d", "#b94739", "#762936"],
    },
    "q3_coverage_pct": {
        "label": "Q3 观测覆盖率",
        "short_label": "观测覆盖",
        "metric_key": "gis_q3_coverage",
        "details_anchor": "gis-q3-coverage",
        "unit": "%",
        "digits": 1,
        "definition": "Q3 质量合格观测天数占 448 个本地已冻结场景的比例，用于识别云遮与质量筛选造成的数据稀疏。",
        "source": "独立复核程序 v3",
        "palette": ["#eff5fb", "#d5e5f2", "#a9cee4", "#73afd0", "#3c89b5", "#1c5d8b"],
    },
    "tree_cover_pct": {
        "label": "树木覆盖比例",
        "short_label": "树木覆盖",
        "metric_key": "gis_tree_cover",
        "details_anchor": "gis-tree-cover",
        "unit": "%",
        "digits": 1,
        "definition": "ESA WorldCover 2020 树木覆盖类别对原生 MODIS 网格的源像元覆盖权重比例。",
        "source": "ESA WorldCover 2020 v100",
        "palette": ["#f2f6e9", "#dce9c5", "#bad497", "#88b966", "#55953f", "#2f6e2d"],
    },
    "built_up_pct": {
        "label": "建成区覆盖比例",
        "short_label": "建成区",
        "metric_key": "gis_built_up",
        "details_anchor": "gis-built-up",
        "unit": "%",
        "digits": 1,
        "definition": "ESA WorldCover 2020 建成区类别对原生 MODIS 网格的源像元覆盖权重比例。",
        "source": "ESA WorldCover 2020 v100",
        "palette": ["#f6f2f0", "#eadbd5", "#d6b9ae", "#bb8c7f", "#965e55", "#6f3d3b"],
    },
    "permanent_water_pct": {
        "label": "近似永久水域比例",
        "short_label": "永久水域",
        "metric_key": "gis_permanent_water",
        "details_anchor": "gis-permanent-water",
        "unit": "%",
        "digits": 1,
        "definition": "ESA WorldCover 2020 永久水体类别的源像元覆盖权重比例，属于近似覆盖比例，不是严格大地测量面积。",
        "source": "ESA WorldCover 2020 v100",
        "palette": ["#f0f7fa", "#d6ebf1", "#a9d7e3", "#72bdd0", "#3d99b5", "#216d91"],
    },
    "mean_elevation_m": {
        "label": "平均表面高程",
        "short_label": "表面高程",
        "metric_key": "gis_mean_elevation",
        "details_anchor": "gis-mean-elevation",
        "unit": "m",
        "digits": 0,
        "definition": "Copernicus DEM GLO-30 数字表面模型聚合到原生 MODIS 网格后的平均表面高程。",
        "source": "Copernicus DEM GLO-30",
        "palette": ["#f4f2e9", "#e5ddc4", "#cec29b", "#aa9d70", "#7d724d", "#51492f"],
    },
}

# 固定上游版本，禁止通过改写数据内的自校验字段绕过复核。
APPROVED_FACILITIES = "b2d3d32a0cfc90c1bfe7475392672525175aa16b058d161dc3bfc51077bb7ba4"
APPROVED_FUSION = "ba082bde9290fb22a0d571fa65c9675c2f845e6245fb49a7f1d9d30a14ef6b03"
ROUTE_FILENAME = "data/gis/duchang_route_evidence.json"
APPROVED_ROUTES = "7831c4e48030b3bc821383103440f6bf80be20fb63320bc1e0990347e1026d47"
APPROVED_BASE = "c72b6d1a9ac9ba2c53bdf3ffdc1aadb14775c15ced2e156674e64be3a8a40237"

FUSION_LAYER_DEFINITIONS = {
    "lst_water_adjusted_c": {
        "label": "水面温差试算（对照）",
        "short_label": "水面温差试算",
        "metric_key": "gis_water_lst_adjusted",
        "details_anchor": "gis-water-lst-adjusted",
        "unit": "°C",
        "digits": 1,
        "definition": "仅在可比格内试算水面占比对应的温差。没有验证陆地气温，不进主图。",
        "source": "MYD11A1.061 × WorldCover",
        "palette": ["#fff7e4", "#fbdca2", "#f4b36c", "#e37a4d", "#b94739", "#762936"],
    },
    "nearest_facility_drive_min": {
        "label": "格心车行估时（代理）",
        "short_label": "格心估时对照",
        "metric_key": "gis_e2sfca_accessibility",
        "details_anchor": "gis-e2sfca-accessibility",
        "unit": "min",
        "digits": 1,
        "definition": "7 个参考点的相邻网格速度假设，未核验道路和开门情况。实际道路另看同院往返。",
        "source": "路网代理图 / 公开节点",
        "palette": ["#eef8f3", "#cdebd9", "#97d5b5", "#5ab88c", "#2d8d67", "#155e43"],
    },
    "e2sfca_score": {
        "label": "参考点供需（代理）",
        "short_label": "供需对照",
        "metric_key": "gis_e2sfca_accessibility",
        "details_anchor": "gis-e2sfca-accessibility",
        "unit": "分",
        "digits": 1,
        "definition": "7 个参考点以假设供给和密度代理计算的两步移动搜寻法对照，未测容量。",
        "source": "格心代理 · 60 分钟",
        "palette": ["#f7fbff", "#deebf7", "#9ecae1", "#4292c6", "#2171b5", "#084594"],
    },
    "hvi_intensity_score": {
        "label": "老年占比与热环境",
        "short_label": "老年占比图",
        "metric_key": "gis_dual_axis_scores",
        "details_anchor": "gis-dual-axis-scores",
        "unit": "分",
        "digits": 1,
        "definition": "结合昼夜地表温度、建成区和树木，查看 65 岁及以上人口占比高的区域。",
        "source": "65 岁及以上 · 占比",
        "palette": ["#fef0d9", "#fdd49e", "#fdbb84", "#fc8d59", "#e34a33", "#b30000"],
    },
    "risk_burden_score": {
        "label": "老年估计量与热环境",
        "short_label": "老年估计量图",
        "metric_key": "gis_dual_axis_scores",
        "details_anchor": "gis-dual-axis-scores",
        "unit": "分",
        "digits": 1,
        "definition": "地表和热环境处理相同，人口项换成 65 岁及以上模型量，供准备物资时核查。",
        "source": "65 岁及以上 · 估计量",
        "palette": ["#f7f4f9", "#e7e1ef", "#c994c7", "#df65b0", "#dd1c77", "#980043"],
    },
}


def _sha256(path: Path) -> str:
    """计算输入文件 SHA-256，形成可追溯指纹。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _project_to_wgs84(x_m: float, y_m: float) -> list[float]:
    """把 MODIS 正弦投影坐标转换为 WGS84 经纬度。"""
    latitude_rad = y_m / MODIS_RADIUS_M
    longitude_rad = x_m / (MODIS_RADIUS_M * math.cos(latitude_rad))
    return [round(math.degrees(longitude_rad), 9), round(math.degrees(latitude_rad), 9)]


def _cell_polygon(row: int, column: int) -> list[list[list[float]]]:
    """生成完整的原生 MODIS 网格四边形，不沿县界裁切。"""
    x_left = MODIS_X_ORIGIN_M + column * MODIS_PIXEL_WIDTH_M
    x_right = x_left + MODIS_PIXEL_WIDTH_M
    y_top = MODIS_Y_ORIGIN_M + row * MODIS_PIXEL_HEIGHT_M
    y_bottom = y_top + MODIS_PIXEL_HEIGHT_M
    ring = [
        _project_to_wgs84(x_left, y_top),
        _project_to_wgs84(x_right, y_top),
        _project_to_wgs84(x_right, y_bottom),
        _project_to_wgs84(x_left, y_bottom),
    ]
    ring.append(ring[0])
    return [ring]


def _great_circle_distance_m(point_a: list[float], point_b: list[float]) -> float:
    """按 MODIS 球体计算两个经纬度点之间的表面距离。"""
    lon_a, lat_a = map(math.radians, point_a)
    lon_b, lat_b = map(math.radians, point_b)
    delta_lon = lon_b - lon_a
    delta_lat = lat_b - lat_a
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * MODIS_RADIUS_M * math.asin(min(1, math.sqrt(haversine)))


def _rectified_ring(center_lon: float, center_lat: float) -> list[list[float]]:
    """生成中心保持、经纬轴对齐的局部等边近似显示格四角。"""
    half_lat_deg = MODIS_PIXEL_WIDTH_M / (2 * MODIS_RADIUS_M) * 180 / math.pi
    half_lon_deg = half_lat_deg / math.cos(math.radians(center_lat))
    return [
        [center_lon - half_lon_deg, center_lat + half_lat_deg],
        [center_lon + half_lon_deg, center_lat + half_lat_deg],
        [center_lon + half_lon_deg, center_lat - half_lat_deg],
        [center_lon - half_lon_deg, center_lat - half_lat_deg],
    ]


def _rectified_corner_shift_summary(features: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """逐格比较近似显示格与原生同名四角，记录最大表面位移。"""
    feature_list = list(features)
    corner_labels = ("NW", "NE", "SE", "SW")
    maximum = {"distance_m": -1.0, "cell_id": None, "corner": None}
    for feature in feature_list:
        properties = feature["properties"]
        rectified_corners = _rectified_ring(
            properties["center_lon_wgs84"],
            properties["center_lat_wgs84"],
        )
        native_corners = feature["geometry"]["coordinates"][0][:4]
        for label, native_corner, rectified_corner in zip(
            corner_labels,
            native_corners,
            rectified_corners,
        ):
            distance_m = _great_circle_distance_m(native_corner, rectified_corner)
            if distance_m > maximum["distance_m"]:
                maximum = {
                    "distance_m": distance_m,
                    "cell_id": feature["id"],
                    "corner": label,
                }
    return {
        "max_corner_shift_m": round(maximum["distance_m"], 6),
        "max_corner_shift_cell_id": maximum["cell_id"],
        "max_corner_shift_corner": maximum["corner"],
        "distance_method": "MODIS 球体上的同名角大圆表面距离",
        "audited_cells": len(feature_list),
    }


def _float(value: str | None) -> float | None:
    if value in (None, ""):
        return None
    return float(value)


def _round(value: float | None, digits: int) -> float | None:
    if value is None:
        return None
    return round(value, digits)


def _quantile(sorted_values: list[float], probability: float) -> float:
    if not sorted_values:
        raise ValueError("无法对空序列计算分位数")
    position = (len(sorted_values) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[lower]
    weight = position - lower
    return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight


def _layer_statistics_for_records(
    records: Iterable[Mapping[str, Any]],
    layer_definitions: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """按图层定义统计全县有效网格极值与六分位数色阶断点。"""
    record_list = list(records)
    statistics: dict[str, dict[str, Any]] = {}
    for field, definition in layer_definitions.items():
        values = sorted(
            float(record[field])
            for record in record_list
            if isinstance(record.get(field), (int, float))
            and not isinstance(record.get(field), bool)
            and math.isfinite(float(record[field]))
        )
        if not values:
            continue
        digits = int(definition["digits"])
        breaks = [
            _round(_quantile(values, probability), digits + 1)
            for probability in (0, 1 / 6, 2 / 6, .5, 4 / 6, 5 / 6, 1)
        ]
        statistics[field] = {
            **definition,
            "valid_cells": len(values),
            "missing_cells": len(record_list) - len(values),
            "min": _round(values[0], digits + 1),
            "median": _round(_quantile(values, .5), digits + 1),
            "max": _round(values[-1], digits + 1),
            "breaks": breaks,
            "classification": "全县有效网格六分位数分级",
        }
    return statistics


def _layer_statistics(features: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    feature_list = list(features)
    return _layer_statistics_for_records(
        [feature["properties"] for feature in feature_list],
        LAYER_DEFINITIONS,
    )


def _is_finite_wgs84(lon: Any, lat: Any) -> bool:
    if (
        not isinstance(lon, (int, float))
        or isinstance(lon, bool)
        or not isinstance(lat, (int, float))
        or isinstance(lat, bool)
    ):
        return False
    lon_f = float(lon)
    lat_f = float(lat)
    return math.isfinite(lon_f) and math.isfinite(lat_f) and -180.0 <= lon_f <= 180.0 and -90.0 <= lat_f <= 90.0


def _assert_no_forbidden_public_fields(records: Iterable[Mapping[str, Any]], context: str) -> None:
    """拦截任何疑似个人住址、手机号、身份证号或未脱敏人口计数字段。"""
    for item in records:
        if not isinstance(item, Mapping):
            raise SpatialEvidenceError("invalid_record", f"{context} 存在非对象记录")
        bad_keys = sorted(set(item.keys()) & _FORBIDDEN_PUBLIC_KEYS)
        if bad_keys:
            raise SpatialEvidenceError(
                "forbidden_pii_field",
                f"{context} 包含禁止公开的敏感字段: {', '.join(bad_keys)}",
            )
        for key, value in item.items():
            if isinstance(value, str):
                if _PHONE_PII_RE.search(value) or _ID_CARD_PII_RE.search(value):
                    raise SpatialEvidenceError(
                        "forbidden_pii_pattern",
                        f"{context} 字段 {key} 检测到疑似手机号或证件号 PII",
                    )


def _canonical_payload_sha256(payload: Mapping[str, Any]) -> str:
    """按 Wave 1 规范计算去除 integrity 节点后的确定性 SHA-256。"""
    clean = {k: v for k, v in payload.items() if k != "integrity"}
    encoded = json.dumps(
        clean,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _verify_canonical_integrity(payload: Mapping[str, Any], label: str) -> str:
    """严格失败关闭校验 integrity.payload_sha256，防篡改与静默降级。"""
    integrity = payload.get("integrity")
    if not isinstance(integrity, Mapping):
        raise SpatialEvidenceError("missing_integrity", f"{label} 缺少 integrity 校验节点")
    expected_sha = integrity.get("payload_sha256")
    if not isinstance(expected_sha, str) or not _SHA256_HEX_RE.match(expected_sha.lower()):
        raise SpatialEvidenceError("invalid_integrity_sha256", f"{label} integrity.payload_sha256 格式无效")
    actual_sha = _canonical_payload_sha256(payload)
    if actual_sha != expected_sha.lower():
        raise SpatialEvidenceError(
            "integrity_sha256_mismatch",
            f"{label} integrity.payload_sha256 校验未通过，拒绝加载",
        )
    return actual_sha


def _read_json_file(path: Path, label: str) -> dict[str, Any]:
    """读取并解析冻结 JSON 证据文件，失败时显式抛出异常。"""
    try:
        raw_text = path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SpatialEvidenceError("evidence_unreadable", f"无法读取或解析 {label}") from exc
    if not isinstance(payload, dict):
        raise SpatialEvidenceError("invalid_evidence_root", f"{label} 顶层必须为 JSON 对象")
    return payload


def load_public_facilities(path: Path = DEFAULT_PUBLIC_FACILITIES_PATH) -> dict[str, Any]:
    """加载并严格校验公开医疗/公共服务设施清单，仅返回经核验的公开节点。"""
    payload = _read_json_file(path, "duchang_public_facilities.json")
    payload_sha256 = _verify_canonical_integrity(payload, "duchang_public_facilities.json")
    raw_facilities = payload.get("facilities")
    if not isinstance(raw_facilities, list) or not raw_facilities:
        raise SpatialEvidenceError("missing_public_facilities", "公开设施清单为空或结构无效")

    _assert_no_forbidden_public_fields(raw_facilities, "duchang_public_facilities")
    # 也固定清单自身的字节，单独读取设施时不能仅凭文件内部的自校验值。
    if _sha256(path) != APPROVED_FACILITIES:
        raise SpatialEvidenceError("unapproved_facilities", "参考点清单版本未经核验。")

    verified_facilities: list[dict[str, Any]] = []
    for fac in raw_facilities:
        if fac.get("coordinate_verified") is not True:
            continue
        if not _is_finite_wgs84(fac.get("lon"), fac.get("lat")):
            raise SpatialEvidenceError(
                "invalid_facility_coordinate",
                f"公开设施 {fac.get('id')} 坐标超出有效 WGS84 范围",
            )
        verified_facilities.append({
            "id": str(fac.get("id") or ""),
            "name": str(fac.get("name") or ""),
            "facility_type": str(fac.get("facility_type") or ""),
            "township": str(fac.get("township") or ""),
            "lon": round(float(fac["lon"]), 6),
            "lat": round(float(fac["lat"]), 6),
            "capacity_tier": str(fac.get("capacity_tier") or ""),
            "capacity_weight": float(fac.get("capacity_weight") or 1.0),
            "source": str(fac.get("source") or ""),
            "coordinate_verified": True,
            "cell_id": str(fac.get("cell_id") or ""),
            "modis_row_0based": fac.get("modis_row_0based"),
            "modis_col_0based": fac.get("modis_col_0based"),
            "public_facility_notice": "公开公共设施与乡镇代表点，服务容量和营业状态未核实。",
        })

    if not verified_facilities:
        raise SpatialEvidenceError("no_verified_public_facilities", "公开设施清单无 coordinate_verified=True 的节点")

    return {
        "schema_version": payload.get("schema_version"),
        "generated_at_utc": payload.get("generated_at_utc"),
        "county": payload.get("county"),
        "input_geojson_sha256": payload.get("input_geojson_sha256"),
        "overpass_probe": dict(payload.get("overpass_probe") or {}),
        "facility_count": len(verified_facilities),
        "verified_facility_count": len(verified_facilities),
        "facilities": verified_facilities,
        "limitations": list(payload.get("limitations") or []),
        "integrity": dict(payload["integrity"]),
        "payload_sha256": payload_sha256,
        "file_sha256": _sha256(path),
        "notice": "一个卫生院位置和六个公共代表点，零个人住宅点位。仅用于格心供需对照，未核实是否开放。",
    }


def load_spatial_fusion_evidence(
    path: Path = DEFAULT_SPATIAL_FUSION_PATH,
    *,
    facilities_path: Path | None = DEFAULT_PUBLIC_FACILITIES_PATH,
    geojson_path: Path | None = None,
) -> dict[str, Any]:
    """加载并严格校验都昌双轴空间融合、鄱阳湖水体校正与路网可达性证据包。"""
    payload = _read_json_file(path, "duchang_spatial_fusion_evidence.json")
    payload_sha256 = _verify_canonical_integrity(payload, "duchang_spatial_fusion_evidence.json")

    required_sections = (
        "methodology",
        "input_fingerprints",
        "water_lst_correction",
        "network_accessibility_summary",
        "dual_axis_summary",
        "leave_one_out_rank_stability",
        "city_location_16_villages",
        "cells",
    )
    missing_sections = [key for key in required_sections if key not in payload or payload.get(key) is None]
    if missing_sections:
        raise SpatialEvidenceError(
            "missing_spatial_fusion_sections",
            f"空间融合证据包缺少必需节点: {', '.join(missing_sections)}",
        )

    fingerprints = payload["input_fingerprints"]
    if not isinstance(fingerprints, Mapping):
        raise SpatialEvidenceError("invalid_input_fingerprints", "空间融合证据包 input_fingerprints 无效")

    if facilities_path is not None:
        if not facilities_path.is_file():
            raise SpatialEvidenceError("missing_public_facilities_file", "公开设施清单文件缺失")
        actual_fac_sha = _sha256(facilities_path)
        expected_fac_sha = fingerprints.get("duchang_public_facilities_json_sha256")
        if expected_fac_sha != actual_fac_sha:
            raise SpatialEvidenceError(
                "facilities_fingerprint_mismatch",
                "空间融合证据包记录的公开设施清单 SHA-256 与当前文件不一致",
            )

    if geojson_path is not None:
        if not geojson_path.is_file():
            raise SpatialEvidenceError("missing_base_geojson_file", "基础 MODIS GeoJSON 文件缺失")
        actual_geo_sha = _sha256(geojson_path)
        expected_geo_sha = fingerprints.get("duchang_heat_exposure_cells_geojson_sha256")
        if expected_geo_sha != actual_geo_sha:
            raise SpatialEvidenceError(
                "geojson_fingerprint_mismatch",
                "空间融合证据包记录的 GeoJSON SHA-256 与当前文件不一致",
            )

    cells = payload.get("cells")
    villages = payload.get("city_location_16_villages")
    if not isinstance(cells, list) or not cells:
        raise SpatialEvidenceError("missing_fusion_cells", "空间融合证据包 cells 为空")
    if not isinstance(villages, list):
        raise SpatialEvidenceError("invalid_fusion_villages", "空间融合证据包 city_location_16_villages 无效")

    _assert_no_forbidden_public_fields(cells, "duchang_spatial_fusion_evidence.cells")
    _assert_no_forbidden_public_fields(villages, "duchang_spatial_fusion_evidence.villages")

    if payload.get("schema_version") != "2.0.0" or payload_sha256 != APPROVED_FUSION:
        raise SpatialEvidenceError("spatial_revision_unverified", "当前融合资料尚未通过版本复核")
    # 兼容旧端的代理字段。双图人口项使用 ASPECT 模型，不能标为人口实测。
    for cell in cells:
        if cell.get("pop_count_is_proxy") is not True:
            raise SpatialEvidenceError(
                "missing_pop_proxy_flag",
                f"网格 {cell.get('cell_id')} 缺少 pop_count_is_proxy=True 口径声明",
            )

    return {
        **payload,
        "payload_sha256": payload_sha256,
        "file_sha256": _sha256(path),
    }


def load_spatial_fusion_bundle(
    *,
    fusion_path: Path = DEFAULT_SPATIAL_FUSION_PATH,
    facilities_path: Path = DEFAULT_PUBLIC_FACILITIES_PATH,
    geojson_path: Path | None = None,
) -> dict[str, Any]:
    """统一加载并交叉校验空间融合证据包与公开设施清单，生成图层统计与审计摘要。"""
    facilities_data = load_public_facilities(facilities_path)
    fusion_data = load_spatial_fusion_evidence(
        fusion_path,
        facilities_path=facilities_path,
        geojson_path=geojson_path,
    )
    cells_by_id = {
        cell["cell_id"]: cell
        for cell in fusion_data["cells"]
        if isinstance(cell, Mapping) and cell.get("cell_id")
    }
    villages_by_name = {
        row["community"]: row
        for row in fusion_data["city_location_16_villages"]
        if isinstance(row, Mapping) and row.get("community")
    }
    fusion_layers = _layer_statistics_for_records(fusion_data["cells"], FUSION_LAYER_DEFINITIONS)

    audit_summary = {
        "schema_version": fusion_data.get("schema_version"),
        "generated_at_utc": fusion_data.get("generated_at_utc"),
        "methodology": dict(fusion_data["methodology"]),
        "water_lst_correction": dict(fusion_data["water_lst_correction"]),
        "network_accessibility_summary": dict(fusion_data["network_accessibility_summary"]),
        "dual_axis_summary": dict(fusion_data["dual_axis_summary"]),
        "leave_one_out_rank_stability": dict(fusion_data["leave_one_out_rank_stability"]),
        "pop_count_is_proxy": True,
        "public_facilities": {
            "facility_count": facilities_data["facility_count"],
            "verified_facility_count": facilities_data["verified_facility_count"],
            "overpass_probe": facilities_data["overpass_probe"],
            "facilities": facilities_data["facilities"],
            "limitations": facilities_data["limitations"],
            "payload_sha256": facilities_data["payload_sha256"],
            "notice": facilities_data["notice"],
        },
        "fingerprints": {
            "spatial_fusion_file_sha256": fusion_data["file_sha256"],
            "spatial_fusion_payload_sha256": fusion_data["payload_sha256"],
            "public_facilities_file_sha256": facilities_data["file_sha256"],
            "public_facilities_payload_sha256": facilities_data["payload_sha256"],
            "input_fingerprints": dict(fusion_data["input_fingerprints"]),
        },
    }
    return {
        "fusion_evidence": fusion_data,
        "public_facilities": facilities_data,
        "cells_by_id": cells_by_id,
        "villages_by_name": villages_by_name,
        "fusion_layers": fusion_layers,
        "audit_summary": audit_summary,
    }


def merge_spatial_fusion_into_geojson(
    collection: Mapping[str, Any],
    *,
    spatial_fusion_path: Path = DEFAULT_SPATIAL_FUSION_PATH,
    public_facilities_path: Path = DEFAULT_PUBLIC_FACILITIES_PATH,
) -> dict[str, Any]:
    """将经完整性校验的双轴融合字段、水体校正与公开设施点位并入 GeoJSON 集合。"""
    bundle = load_spatial_fusion_bundle(
        fusion_path=spatial_fusion_path,
        facilities_path=public_facilities_path,
        geojson_path=None,
    )
    cells_by_id = bundle["cells_by_id"]
    audit = bundle["audit_summary"]
    facilities = audit["public_facilities"]["facilities"]

    fusion_cell_fields = (
        "lst_water_adjusted_c",
        "poyang_shoreline_flag",
        "nearest_facility_id",
        "nearest_facility_name",
        "nearest_facility_drive_min",
        "nearest_facility_ebike_min",
        "nearest_facility_walk_min",
        "network_distance_km",
        "euclidean_distance_km",
        "detour_ratio",
        "e2sfca_raw",
        "e2sfca_score",
        "reachable",
        "access_mode",
        "E_exposure_score",
        "S_rate_sensitivity_score",
        "A_adaptive_capacity_score",
        "A_adaptive_deficit_score",
        "hvi_intensity_score",
        "risk_burden_score",
        "hvi_intensity_rank_county",
        "risk_burden_rank_county",
        "pop_count_is_proxy",
        "population_density_proxy",
        "comparison_status", "night_lst_c", "night_dates", "paired_dates", "population_source",
        "amount01", "share01", "heat01", "surface01",
    )

    merged_features: list[dict[str, Any]] = []
    for raw_feature in collection.get("features", []):
        feature = json.loads(json.dumps(raw_feature, ensure_ascii=False))
        props = feature.get("properties") or {}
        if props.get("feature_type") == "modis_cell":
            cid = props.get("cell_id") or feature.get("id")
            fusion_cell = cells_by_id.get(cid)
            if fusion_cell is None:
                raise SpatialEvidenceError(
                    "missing_fusion_cell",
                    f"空间融合证据包缺少网格 {cid} 的指标记录",
                )
            for field in fusion_cell_fields:
                if field in fusion_cell:
                    props[field] = fusion_cell[field]
            feature["properties"] = props
        if props.get("feature_type") != "public_facility":
            merged_features.append(feature)

    for fac in facilities:
        merged_features.append({
            "type": "Feature",
            "id": fac["id"],
            "geometry": {
                "type": "Point",
                "coordinates": [fac["lon"], fac["lat"]],
            },
            "properties": {
                "feature_type": "public_facility",
                "facility_id": fac["id"],
                "name": fac["name"],
                "facility_type": fac["facility_type"],
                "township": fac["township"],
                "capacity_tier": fac["capacity_tier"],
                "capacity_weight": fac["capacity_weight"],
                "source": fac["source"],
                "coordinate_verified": True,
                "cell_id": fac["cell_id"],
                "public_facility_notice": "公开公共设施点位，非个人家庭住址",
            },
        })

    metadata = json.loads(json.dumps(collection.get("metadata") or {}, ensure_ascii=False))
    layers = dict(metadata.get("layers") or {})
    layers.update(bundle["fusion_layers"])
    metadata["layers"] = layers
    metadata["water_lst_correction"] = audit["water_lst_correction"]
    metadata["network_accessibility_summary"] = audit["network_accessibility_summary"]
    metadata["dual_axis_summary"] = audit["dual_axis_summary"]
    metadata["leave_one_out_rank_stability"] = audit["leave_one_out_rank_stability"]
    metadata["spatial_fusion_methodology"] = audit["methodology"]
    metadata["spatial_fusion_fingerprints"] = audit["fingerprints"]
    metadata["public_facilities"] = audit["public_facilities"]
    metadata["pop_count_is_proxy"] = True

    return {
        "type": "FeatureCollection",
        "name": collection.get("name", "duchang_heat_exposure_cells"),
        "metadata": metadata,
        "features": merged_features,
    }


def _validated_hard_failure_count(validation: dict[str, Any]) -> int:
    """验证冻结复核报告，任一必需字段缺失或异常时停止发布。"""
    hard_failure_count = validation.get("hard_failure_count")
    passed = (
        validation.get("status") == "pass"
        and validation.get("validation_pass") is True
        and type(hard_failure_count) is int
        and hard_failure_count == 0
    )
    if not passed:
        raise ValueError("独立复核报告未通过，停止生成 GIS 数据")
    return hard_failure_count


def build_public_geojson(
    universe_path: Path,
    observation_path: Path,
    boundary_path: Path,
    validation_path: Path,
    output_path: Path,
    *,
    spatial_fusion_path: Path | None = DEFAULT_SPATIAL_FUSION_PATH,
    public_facilities_path: Path | None = DEFAULT_PUBLIC_FACILITIES_PATH,
) -> dict[str, Any]:
    """从已冻结审计产物生成不含个人信息的公开 GIS 数据，并可并入双轴空间融合与公开设施图层。"""
    universe_rows = _read_csv(universe_path)
    observation_rows = {row["cell_id"]: row for row in _read_csv(observation_path)}
    validation = json.loads(validation_path.read_text(encoding="utf-8"))
    boundary_collection = json.loads(boundary_path.read_text(encoding="utf-8"))

    if len(universe_rows) != 2593:
        raise ValueError(f"县域网格数应为 2593，当前为 {len(universe_rows)}")
    if set(observation_rows) != {row["cell_id"] for row in universe_rows}:
        raise ValueError("网格宇宙与观测摘要的 cell_id 不完全一致")
    hard_failure_count = _validated_hard_failure_count(validation)
    if len(boundary_collection.get("features", [])) != 1:
        raise ValueError("县界文件应仅含一个要素")

    cell_features: list[dict[str, Any]] = []
    for universe in universe_rows:
        observation = observation_rows[universe["cell_id"]]
        row = int(universe["modis_row_0based"])
        column = int(universe["modis_col_0based"])
        positive_population = universe["positive_population"] == "1"
        center_lon = float(universe["center_longitude_wgs84"])
        center_lat = float(universe["center_latitude_wgs84"])
        polygon = _cell_polygon(row, column)

        # 中心点是空间筛选依据，生成后再次校验投影转换。
        corner_lons = [point[0] for point in polygon[0][:-1]]
        corner_lats = [point[1] for point in polygon[0][:-1]]
        projected_center = _project_to_wgs84(
            MODIS_X_ORIGIN_M + (column + .5) * MODIS_PIXEL_WIDTH_M,
            MODIS_Y_ORIGIN_M + (row + .5) * MODIS_PIXEL_HEIGHT_M,
        )
        if abs(projected_center[0] - center_lon) > 1e-6 or abs(projected_center[1] - center_lat) > 1e-6:
            raise ValueError(f"{universe['cell_id']} 中心点投影校验失败")
        if not (min(corner_lons) <= center_lon <= max(corner_lons) and min(corner_lats) <= center_lat <= max(corner_lats)):
            raise ValueError(f"{universe['cell_id']} 中心点不在网格包围盒内")

        age_share = _float(universe["duchang_population_65plus_share"]) if positive_population else None
        cell_features.append({
            "type": "Feature",
            "id": universe["cell_id"],
            "geometry": {"type": "Polygon", "coordinates": polygon},
            "properties": {
                "feature_type": "modis_cell",
                "cell_id": universe["cell_id"],
                "modis_tile": universe["modis_tile"],
                "modis_row_0based": row,
                "modis_col_0based": column,
                "center_lon_wgs84": round(center_lon, 9),
                "center_lat_wgs84": round(center_lat, 9),
                "positive_population_support": positive_population,
                "age65_share_pct": _round(age_share * 100 if age_share is not None else None, 4),
                "q3_lst_c_mean": _round(_float(observation["q3_lst_c_mean"]), 4),
                "q3_dates": int(observation["q3_dates"]),
                "local_available_dates": int(observation["local_available_dates"]),
                "q3_coverage_pct": _round(float(observation["q3_fraction_of_local_dates"]) * 100, 4),
                "tree_cover_pct": _round(float(universe["tree_cover_fraction"]) * 100, 4),
                "built_up_pct": _round(float(universe["built_up_fraction"]) * 100, 4),
                "permanent_water_pct": _round(float(universe["permanent_water_fraction_area_weighted"]) * 100, 4),
                "mean_elevation_m": _round(_float(universe["mean_elevation_m"]), 4),
            },
        })

    layer_statistics = _layer_statistics(cell_features)
    positive_cells = sum(feature["properties"]["positive_population_support"] for feature in cell_features)
    total_q3_cell_days = sum(feature["properties"]["q3_dates"] for feature in cell_features)
    rectified_corner_shift = _rectified_corner_shift_summary(cell_features)

    source_boundary = boundary_collection["features"][0]
    boundary_feature = {
        "type": "Feature",
        "id": "duchang-research-boundary",
        "geometry": source_boundary["geometry"],
        "properties": {
            "feature_type": "study_boundary",
            "name_zh": "都昌县研究边界",
            "name_en": source_boundary.get("properties", {}).get("shapeName", "Duchang County"),
            "shape_id": source_boundary.get("properties", {}).get("shapeID"),
            "boundary_level": source_boundary.get("properties", {}).get("shapeType", "ADM3"),
            "boundary_notice": "geoBoundaries 研究边界，仅用于空间筛选与学术展示，不作为法定行政边界凭证。",
        },
    }

    metadata = {
        "title": "都昌县 1 km 网格级热暴露 GIS",
        "schema_version": "1.2.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "study_period": {
            "start": "2020-06-01",
            "end": "2024-08-31",
            "season": "每年 6 月 1 日至 8 月 31 日",
            "calendar_dates": 460,
            "official_catalog_scenes": 449,
            "local_frozen_scenes": 448,
        },
        "spatial_definition": {
            "display_crs": "EPSG:4326 (WGS84)",
            "native_grid_crs": "MODIS Sinusoidal, sphere radius 6371007.181 m",
            "native_sphere_radius_m": MODIS_RADIUS_M,
            "native_nominal_resolution_m": MODIS_PIXEL_WIDTH_M,
            "selection_rule": "MODIS h28v06 原生网格中心点严格位于都昌县研究边界内",
            "geometry_rule": "GeoJSON 保留完整原生网格且不沿县界裁切；网页可切换制图显示几何",
            "display_geometry": {
                "default_mode": "rectified",
                "available_modes": ["rectified", "native"],
                "rectified_method": "以原生网格中心为锚点，生成中心保持、经纬轴对齐的局部等边近似显示格",
                "rectified_formula": "delta_lat_deg=(p/(2R))*180/pi; delta_lon_deg=delta_lat_deg/cos(latitude_center_rad)",
                "rectified_corner_shift_audit": rectified_corner_shift,
                "native_geometry_preserved": True,
                "native_geometry_field": "feature.geometry",
                "rectified_geometry_analysis_use": False,
                "limitation": "近似显示格仅用于页面制图、点击和比较；点落格、边界相交与精确空间分析应使用原生 GeoJSON 几何",
            },
            "county_center_cells": len(cell_features),
            "positive_population_support_cells": positive_cells,
            "zero_population_support_cells": len(cell_features) - positive_cells,
        },
        "quality_summary": {
            "independent_validation": "pass",
            "hard_failures": hard_failure_count,
            "q3_valid_cell_days": total_q3_cell_days,
            "q3_definition": "Q3 包含 mandatory QA 00 或 01 且 LST 原始编码有效的 Aqua 白天晴空观测",
        },
        "interpretation_ceiling": [
            "地表温度不等同于 2 米气温、室内温度或人体体感温度。",
            "65 岁及以上人口比例来自模型化栅格，不是个人记录或逐户普查微数据。",
            "各图层用于描述空间暴露与背景条件，不能单独解释个人健康风险或因果效应。",
            "云遮和质量筛选使有效观测在空间上不均匀，应与观测覆盖图层联合阅读。",
        ],
        "source_versions": [
            {"dataset": "NASA Aqua MODIS Land Surface Temperature", "product": "MYD11A1.061", "doi": "10.5067/MODIS/MYD11A1.061"},
            {"dataset": "ASPECT age-structured population", "version": "2020, 100 m", "doi": "10.1038/s41597-025-05401-1"},
            {"dataset": "ESA WorldCover", "version": "2020 v100, 10 m", "doi": "10.5281/zenodo.5571936"},
            {"dataset": "Copernicus DEM", "version": "GLO-30 DSM", "doi": "10.5270/ESA-c5d3d65"},
            {"dataset": "geoBoundaries", "version": "ADM3 research boundary", "doi": "10.1371/journal.pone.0231866"},
        ],
        "input_fingerprints": [
            {"logical_name": "cell_universe.csv", "sha256": _sha256(universe_path)},
            {"logical_name": "cell_observation_summary.csv", "sha256": _sha256(observation_path)},
            {"logical_name": "duchang_boundary.geojson", "sha256": _sha256(boundary_path)},
            {"logical_name": "independent_validation_report.json", "sha256": _sha256(validation_path)},
        ],
        "layers": layer_statistics,
    }

    collection = {
        "type": "FeatureCollection",
        "name": "duchang_heat_exposure_cells",
        "metadata": metadata,
        "features": [boundary_feature, *cell_features],
    }
    if spatial_fusion_path is not None and public_facilities_path is not None:
        collection = merge_spatial_fusion_into_geojson(
            collection,
            spatial_fusion_path=spatial_fusion_path,
            public_facilities_path=public_facilities_path,
        )
    elif spatial_fusion_path is not None or public_facilities_path is not None:
        raise SpatialEvidenceError(
            "incomplete_fusion_paths",
            "空间融合证据包与公开设施清单必须成对校验后才能发布",
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(collection, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return collection


def build_enriched_public_geojson(
    *,
    geojson_path: Path = DEFAULT_GEOJSON_PATH,
    spatial_fusion_path: Path = DEFAULT_SPATIAL_FUSION_PATH,
    public_facilities_path: Path = DEFAULT_PUBLIC_FACILITIES_PATH,
) -> dict[str, Any]:
    """从冻结 GeoJSON 与空间融合证据包实时合成经完整性校验的公开 GeoJSON 集合。"""
    base_collection = _read_json_file(geojson_path, "duchang_heat_exposure_cells.geojson")
    bundle = load_spatial_fusion_bundle(
        fusion_path=spatial_fusion_path,
        facilities_path=public_facilities_path,
        geojson_path=geojson_path,
    )
    _assert_no_forbidden_public_fields(
        [
            feature.get("properties") or {}
            for feature in base_collection.get("features", [])
            if isinstance(feature, Mapping)
        ],
        "duchang_heat_exposure_cells.geojson",
    )
    merged = merge_spatial_fusion_into_geojson(
        base_collection,
        spatial_fusion_path=spatial_fusion_path,
        public_facilities_path=public_facilities_path,
    )
    merged["metadata"]["spatial_fusion_bundle_sha256"] = bundle["audit_summary"]["fingerprints"][
        "spatial_fusion_payload_sha256"
    ]
    return merged


def render_heat_exposure_gis():
    """渲染登录后的学术 GIS 原型，并对空间融合与公开设施包做严格完整性校验。"""
    # 构建器无需 Flask 环境，页面依赖在渲染时再加载。
    from flask import current_app, render_template, url_for

    static_dir = Path(current_app.static_folder)
    static_path = static_dir / PUBLIC_GEOJSON_FILENAME
    try:
        static_version = int(static_path.stat().st_mtime)
    except OSError:
        static_version = None
    url_values = {"filename": PUBLIC_GEOJSON_FILENAME}
    if static_version is not None:
        url_values["v"] = static_version

    fusion_path = static_dir / SPATIAL_FUSION_FILENAME
    facilities_path = static_dir / PUBLIC_FACILITIES_FILENAME
    spatial_fusion_available = False
    spatial_fusion_url = None
    public_facilities_url = None
    spatial_fusion_audit = None
    public_facilities: list[dict[str, Any]] = []
    fusion_layers: dict[str, Any] = {}
    fusion_layer_order: list[str] = []

    base_verified = False
    comparison_config = {"base": APPROVED_BASE}
    try:
        if not static_path.is_file() or _sha256(static_path) != APPROVED_BASE:
            raise SpatialEvidenceError("base_version", "原生网格版本不符")
        # 基础图层独立核验。融合包缺失时仍可查看基础图，反之不成立。
        base_verified = True
        bundle = load_spatial_fusion_bundle(
            fusion_path=fusion_path,
            facilities_path=facilities_path,
            geojson_path=static_path if static_path.is_file() else None,
        )
        fusion_mtime = int(fusion_path.stat().st_mtime)
        facilities_mtime = int(facilities_path.stat().st_mtime)
        spatial_fusion_available = True
        spatial_fusion_url = url_for("static", filename=SPATIAL_FUSION_FILENAME, v=fusion_mtime)
        public_facilities_url = url_for("static", filename=PUBLIC_FACILITIES_FILENAME, v=facilities_mtime)
        spatial_fusion_audit = bundle["audit_summary"]
        public_facilities = bundle["audit_summary"]["public_facilities"]["facilities"]
        fusion_layers = bundle["fusion_layers"]
        comparison_config.update({
            "fusion": {"url": spatial_fusion_url, "hash": spatial_fusion_audit["fingerprints"]["spatial_fusion_file_sha256"]},
            "markers": [{key: m[key] for key in ("name", "lon", "lat", "cell_id")} for m in public_facilities],
            "layers": fusion_layers,
        })
        route_path = static_dir / ROUTE_FILENAME
        try:
            if _sha256(route_path) == APPROVED_ROUTES:
                comparison_config["routes"] = {"url": url_for("static", filename=ROUTE_FILENAME,
                                                             v=APPROVED_ROUTES[:16]), "hash": APPROVED_ROUTES}
        except OSError:
            current_app.logger.warning("路程证据缺失，保留其他已核实图层")
    except (SpatialEvidenceError, OSError, ValueError) as exc:
        # 证据包损坏或缺失时 fail-closed，绝不用演示数值填充页面。
        current_app.logger.warning("空间融合与公开设施证据包未通过完整性校验: %s", exc)

    return render_template(
        "heat_exposure_gis.html",
        base_verified=base_verified,
        gis_data_url=url_for("static", **url_values) if base_verified else None,
        comparison_config=comparison_config,
        default_cell_id=DEFAULT_CELL_ID,
        spatial_fusion_available=spatial_fusion_available,
        spatial_fusion_url=spatial_fusion_url,
        public_facilities_url=public_facilities_url,
        spatial_fusion_audit=spatial_fusion_audit,
        public_facilities=public_facilities,
        fusion_layers=fusion_layers,
        fusion_layer_order=fusion_layer_order,
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="构建都昌县热暴露 GIS GeoJSON")
    subparsers = parser.add_subparsers(dest="command", required=True)
    build = subparsers.add_parser("build", help="生成公开 GeoJSON")
    build.add_argument("--universe", required=True, type=Path)
    build.add_argument("--observations", required=True, type=Path)
    build.add_argument("--boundary", required=True, type=Path)
    build.add_argument("--validation", required=True, type=Path)
    build.add_argument("--output", required=True, type=Path)
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    if args.command == "build":
        collection = build_public_geojson(
            args.universe,
            args.observations,
            args.boundary,
            args.validation,
            args.output,
        )
        metadata = collection["metadata"]
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "cell_count": metadata["spatial_definition"]["county_center_cells"],
                    "validation": metadata["quality_summary"]["independent_validation"],
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()

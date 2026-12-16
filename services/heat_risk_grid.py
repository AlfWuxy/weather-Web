"""医生工作台发布网格的读取、坐标转换与边界匹配。"""
from __future__ import annotations

import hashlib
import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CELLS_GEOJSON_FILENAME = "data/gis/duchang_heat_exposure_cells.geojson"
WORKBENCH_FILENAME = "data/gis/duchang_heat_risk_workbench.json"
EARTH_RADIUS_KM = 6371.0088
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

def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def geometry_bounds(geometry):
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    points = [point for polygon in polygons for point in polygon[0]]
    return min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points)


def static_asset_path(filename: str) -> Path:
    return PROJECT_ROOT / "static" / filename


@lru_cache(maxsize=4)
def _load_workbench(mtime: float) -> dict[str, Any]:
    return json.loads(static_asset_path(WORKBENCH_FILENAME).read_text(encoding="utf-8"))


def load_workbench() -> dict[str, Any]:
    path = static_asset_path(WORKBENCH_FILENAME)
    return _load_workbench(path.stat().st_mtime)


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


def geometry_covers(lon, lat, geometry):
    """多边形包含边界，排除孔洞内部；同时支持 MultiPolygon。"""
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    for polygon in polygons:
        if _ring_relation(lon, lat, polygon[0]) >= 0 and not any(
            _ring_relation(lon, lat, hole) > 0 for hole in polygon[1:]
        ):
            return True
    return False


@lru_cache(maxsize=4)
def _cell_polygons(mtime):
    collection = json.loads(static_asset_path(CELLS_GEOJSON_FILENAME).read_text(encoding="utf-8"))
    cells = []
    for feature in collection["features"]:
        if feature["properties"].get("feature_type") != "modis_cell":
            continue
        geometry = feature["geometry"]
        bounds = geometry_bounds(geometry)
        cells.append((feature["properties"]["cell_id"], bounds, geometry))
    return sorted(cells, key=lambda cell: cell[0])


def locate_cell(lon: float, lat: float) -> str | None:
    """按发布网格实际多边形落格；共边点取字典序首格，范围外返回空。"""
    path = static_asset_path(CELLS_GEOJSON_FILENAME)
    for cell_id, (west, south, east, north), geometry in _cell_polygons(path.stat().st_mtime):
        if west - 1e-10 <= lon <= east + 1e-10 and south - 1e-10 <= lat <= north + 1e-10 and geometry_covers(lon, lat, geometry):
            return cell_id
    return None


def locate_township(lon, lat, townships):
    """村乡镇按村点落界；边界按名称确定，缝隙不猜测行政归属。"""
    for feature in sorted(townships, key=lambda item: item["properties"]["name_zh"]):
        if geometry_covers(lon, lat, feature["geometry"]):
            return feature["properties"]["name_zh"]
    return None

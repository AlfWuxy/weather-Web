"""医生工作台发布网格的读取、坐标转换与边界匹配。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple

from utils.file_digest import HAS_STAT_CHANGE_TIME, file_revision, stream_sha256
from utils.parsers import parse_finite_number

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CELLS_GEOJSON_FILENAME = "data/gis/duchang_heat_exposure_cells.geojson"
WORKBENCH_FILENAME = "data/gis/duchang_heat_risk_workbench.json"
EARTH_RADIUS_KM = 6371.0088
_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323
_POINT_MEASURE_LIMITS = {
    "static_score": (0, 100), "hotspot": (-2, 2), "facility_km": (0, math.inf),
    "population": (0, math.inf), "elderly_ratio": (0, 1),
}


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
    with path.open("rb") as handle:
        return stream_sha256(handle)


CellPolygon = tuple[str, tuple[float, float, float, float], dict[str, Any]]


class FileStamp(NamedTuple):
    path: Path
    revision: tuple[int, ...] | str

    def read_bytes(self) -> bytes:
        """只缓存与版本匹配的内容，避免发布或回滚时将新数据记在旧键下。"""
        with self.path.open("rb") as stream:
            data = stream.read()
            if isinstance(self.revision, str):
                matches = hashlib.sha256(data).hexdigest() == self.revision
            else:
                matches = file_revision(os.fstat(stream.fileno())) == self.revision
        if not matches:
            raise OSError("读取时网格或点位文件已变更")
        return data

    def read_json(self) -> Any:
        return json.loads(self.read_bytes().decode("utf-8"))


class GridFiles(NamedTuple):
    geometry: FileStamp
    workbench: FileStamp


def file_stamp(path: Path) -> FileStamp:
    """点位、网格和工作台的缓存共同区分来源路径和发布版本。"""
    return FileStamp(path, file_revision(path.stat()) if HAS_STAT_CHANGE_TIME else file_sha256(path))


def geometry_bounds(geometry):
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    points = [point for polygon in polygons for point in polygon[0]]
    return min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points)


def static_asset_path(filename: str) -> Path:
    return PROJECT_ROOT / "static" / filename


def current_grid_files() -> GridFiles:
    return GridFiles(file_stamp(static_asset_path(CELLS_GEOJSON_FILENAME)),
                     file_stamp(static_asset_path(WORKBENCH_FILENAME)))


@lru_cache(maxsize=4)
def _load_workbench(source: FileStamp) -> dict[str, Any]:
    return source.read_json()


def load_workbench(source: FileStamp | None = None) -> dict[str, Any]:
    return _load_workbench(source or file_stamp(static_asset_path(WORKBENCH_FILENAME)))


def risk_level(value: object) -> int | None:
    """只接受 JSON 数字中 0–4 的整数值，布尔值和数字字符串均不算等级。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value in range(5):
        return int(value)
    return None


def is_scored_land(land: object, scored: object) -> bool:
    """与页面一致，仅数值 1 表示陆地或已评分。"""
    return risk_level(land) == 1 and risk_level(scored) == 1


def point_measurements(point: dict[str, Any]) -> dict[str, Any]:
    """保留点位已有的数值字段，非有限值、布尔、文本和越界值按缺测处理。"""
    values = {}
    for key, (minimum, maximum) in _POINT_MEASURE_LIMITS.items():
        if key not in point:
            continue
        raw = point[key]
        number = parse_finite_number(raw) if isinstance(raw, (int, float)) else None
        valid = number is not None and minimum <= number <= maximum
        if key == "hotspot":
            valid = valid and number in range(-2, 3)
        values[key] = raw if valid else None
    return values


def point_grid_risk(fields: dict[str, Any], index: int | None) -> dict[str, Any]:
    """从匹配网格取出点位评分。等级无效时仍保留独立的地理距离。"""
    def cell_value(column: str, absent: Any = None) -> Any:
        if column not in fields:
            return absent
        values = fields[column]
        if index is not None and isinstance(values, list) and 0 <= index < len(values):
            return values[index]
        return None

    # 缺整列时兼容只提供等级的输入，已给出的掩码必须有本格的有效标志。
    eligible = is_scored_land(cell_value("land", 1), cell_value("scored", 1))
    level = risk_level(cell_value("level")) if eligible else None
    return {
        "static_level": level,
        "risk_data_status": "available" if level is not None else "no_grid_data",
        **point_measurements({
            "static_score": cell_value("score") if level is not None else None,
            "hotspot": cell_value("gi_bin") if level is not None else 0,
            "facility_km": cell_value("facility_km"),
        }),
    }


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


def valid_cell_id(value: object) -> bool:
    """标识按原值关联。纯空白或只含字节序标记的值无法标识网格。"""
    return isinstance(value, str) and bool(value.replace("\ufeff", "").strip())


def index_cell_ids(values: object) -> dict[str, int]:
    """只接受可一一对应的标识列。整列作废能避免同一格静默采用首行或末行。"""
    if not isinstance(values, list):
        return {}
    rows: dict[str, int] = {}
    for i, value in enumerate(values):
        if not valid_cell_id(value) or value in rows:
            return {}
        rows[value] = i
    return rows


class CellLayer(NamedTuple):
    boundary: dict[str, Any] | None
    polygons: list[CellPolygon]
    sha256: str


@lru_cache(maxsize=4)
def cell_geometries(source: FileStamp) -> CellLayer:
    """县界、多边形与来源指纹取自同一份已核验的字节。"""
    data = source.read_bytes()
    digest = source.revision if isinstance(source.revision, str) else hashlib.sha256(data).hexdigest()
    collection = json.loads(data.decode("utf-8"))
    boundary = None
    cells = []
    for feature in collection["features"]:
        kind = feature["properties"].get("feature_type")
        if kind == "study_boundary" and boundary is None:
            boundary = feature["geometry"]
        if kind != "modis_cell":
            continue
        geometry = feature["geometry"]
        bounds = geometry_bounds(geometry)
        cells.append((feature["properties"].get("cell_id"), bounds, geometry))
    if not index_cell_ids([cell[0] for cell in cells]):
        logger.warning("几何网格 ID 无效，暂不匹配村点")
        cells = []
    return CellLayer(boundary, sorted(cells, key=lambda cell: cell[0]), digest)


def locate_cell(lon: float, lat: float, source: FileStamp | None = None) -> str | None:
    """按发布网格实际多边形落格；共边点取字典序首格，范围外返回空。"""
    cells = cell_geometries(source or file_stamp(static_asset_path(CELLS_GEOJSON_FILENAME))).polygons
    for cell_id, (west, south, east, north), geometry in cells:
        if west - 1e-10 <= lon <= east + 1e-10 and south - 1e-10 <= lat <= north + 1e-10 and geometry_covers(lon, lat, geometry):
            return cell_id
    return None


@lru_cache(maxsize=4)
def _score_rows(files: GridFiles) -> tuple[dict[str, Any], dict[str, int]]:
    layer = cell_geometries(files.geometry)
    payload = load_workbench(files.workbench)
    metadata = payload.get("metadata")
    inputs = metadata.get("input_fingerprints") if isinstance(metadata, dict) else None
    # 逐文件发布时，ID 相同的两批网格也可能有不同的边界。
    if not isinstance(inputs, list):
        inputs = []
    expected = [
        row.get("sha256") for row in inputs
        if isinstance(row, dict) and row.get("logical_name") == files.geometry.path.name
    ]
    if expected != [layer.sha256]:
        logger.warning("无法验证评分所用的几何文件，暂不生成村点评分")
        return {}, {}
    fields = payload.get("cells")
    if not isinstance(fields, dict):
        logger.warning("网格评分表缺失，暂不生成村点评分")
        return {}, {}
    rows = index_cell_ids(fields.get("cell_id"))
    if not rows or rows.keys() != {cell[0] for cell in layer.polygons}:
        logger.warning("评分与几何网格 ID 无法一一对应，暂不生成村点评分")
        return {}, {}
    return fields, rows


def match_grid_cell(lon: float, lat: float, files: GridFiles) -> dict[str, Any]:
    """站内村点和外部目录按同一格定位，再按 ID 查询该发布版本的评分行。"""
    cell_id = locate_cell(lon, lat, files.geometry)
    fields, rows = _score_rows(files)
    index = rows.get(cell_id) if cell_id is not None else None
    return {"cell_id": cell_id, **point_grid_risk(fields, index)}


def locate_township(lon, lat, townships):
    """村乡镇按村点落界；边界按名称确定，缝隙不猜测行政归属。"""
    for feature in sorted(townships, key=lambda item: item["properties"]["name_zh"]):
        if geometry_covers(lon, lat, feature["geometry"]):
            return feature["properties"]["name_zh"]
    return None

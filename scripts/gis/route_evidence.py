"""离线生成或逐字节核对都昌公共路网资料层。模块不联网，不接收住址。"""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
from types import SimpleNamespace

import numpy as np

from . import route_evidence_sources as sources
from . import route_evidence_graph as graph
from . import route_evidence_paths as paths
from .route_evidence_sources import require

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "static/data/gis"
GIT = "c13fb7663446cf756e2e1e411419dcc2bb4863f5"
GRID = "c72b6d1a9ac9ba2c53bdf3ffdc1aadb14775c15ced2e156674e64be3a8a40237"
PUBLIC = {
    "settlements": "94820dbd33033c1f6ee8728b54037ecbc99c5bd2ca6a47077e373095471cc8ad",
    "resources": "843f69752e2a8092be9038e5bc627cd00ba0f318197cd0c3bb2301e36e276bb7",
}
RADII = (100, 200, 250, 500)
FACILITY_LIMIT = 200
SCHEMA = "duchang-route-evidence/v1"


def pinned(blob, digest):
    require(sha256(blob).hexdigest() == digest, "公开地理版本不一致，停止复算")
    return json.loads(blob)


def public_points(repo, key, *, snapshot=None):
    require(key in PUBLIC, "未列明的输入")
    if snapshot is not None:
        # 浅克隆也可用同一提交的两份公开快照。只收固定文件名，解析前逐字节验指纹。
        file = snapshot / f"duchang_{key}.geojson"
        require(file.is_file() and not file.is_symlink(), "公开地理快照缺失")
        return pinned(file.read_bytes(), PUBLIC[key])
    blob = subprocess.check_output(
        [
            "git",
            "--no-replace-objects",
            "-C",
            str(repo),
            "cat-file",
            "blob",
            f"{GIT}:data/gis/duchang_{key}.geojson",
        ]
    )
    return pinned(blob, PUBLIC[key])


def locate(rings, point, keys):
    """按原生凸四边形落格。共边或共角按格号字典序，仅供冻结的格网。"""
    edge = np.roll(rings, -1, axis=1) - rings
    delta = point - rings
    cross = delta[:, :, 0] * edge[:, :, 1] - delta[:, :, 1] * edge[:, :, 0]
    inside = (cross >= -1e-12).all(axis=1) | (cross <= 1e-12).all(axis=1)
    return min((keys[i] for i in np.flatnonzero(inside)), default=None)


def read_points(repo, *, snapshot=None):
    features = pinned((DATA / "duchang_heat_exposure_cells.geojson").read_bytes(), GRID)["features"]
    rings = np.array([f["geometry"]["coordinates"][0][:4] for f in features[1:]])
    cells = {}
    centers = []
    ids = []
    for f in features[1:]:
        p = f["properties"]
        key = p["cell_id"]
        status = (
            "no_population"
            if not p["positive_population_support"]
            else ("water_review" if p["permanent_water_pct"] >= 50 else "eligible")
        )
        cells[key] = dict(status=status, center=None, settlements=[])
        if status == "eligible":
            centers.append([p["center_lon_wgs84"], p["center_lat_wgs84"]])
            ids.append(key)
    require(len(cells) == 2593 and len(ids) == 1606, "网格口径不匹配")
    public = public_points(repo, "settlements", snapshot=snapshot)
    keys = list(cells)
    points = []
    point_cells = []
    counts = Counter()
    origin = Counter()
    for f in public["features"]:
        p = f["properties"]
        require(
            p["kind"] == "settlement"
            and p["verification_status"] == "publicly_listed"
            and "WGS84" in p["coordinate_source"]
            and p["source_type"] in {"osm", "geonames"},
            "非公开聚落或坐标系不明",
        )
        origin[p["source_type"]] += 1
        if p["potential_duplicate"]:
            continue
        xy = f["geometry"]["coordinates"]
        key = locate(rings, xy, keys)
        if key is not None and cells[key]["status"] == "eligible":
            points.append(xy)
            point_cells.append(key)
            counts[p["source_type"]] += 1
    require(len(points) == 439 and len(set(point_cells)) == 391, "聚落去重或落格变化")
    resources = public_points(repo, "resources", snapshot=snapshot)
    require(resources["coordinate_reference_system"] == "WGS84", "机构坐标系不明")
    facilities = []
    for f in resources["features"]:
        p = f["properties"]
        if p["kind"] == "medical" and p["inventory_ids"] and p["type"] == "health_centre":
            require(
                p["coordinate_precision"] == "approximate"
                and p["current_opening_status"] == "unknown"
                and p["verification_status"] == "publicly_listed",
                "机构状态需要重新核查",
            )
            facilities.append(f["geometry"]["coordinates"])
    require(len(facilities) == 19 and len(set(map(tuple, facilities))) == 19, "卫生院参考点数量变化")
    xy = np.asarray(centers + points + facilities)
    require(np.isfinite(xy).all() and all(graph.in_box(p, graph.SMALL) for p in xy), "坐标超出研究范围")
    return SimpleNamespace(
        xy=xy,
        cells=cells,
        ids=ids,
        point_cells=point_cells,
        ndest=len(facilities),
        origin=dict(origin),
        retained=dict(counts),
        point_date=public["retrieved_at"],
        facility_date=resources["retrieved_at"],
    )


def metadata(s):
    return dict(
        schema=SCHEMA,
        scenarios=list(paths.SCENARIOS),
        facility_limit_m=FACILITY_LIMIT,
        origin_limits_m=list(RADII),
        mode="drive",
        destination="health_centre",
        interpretation="公开参考点间静态道路资料。未核验两端接入、实时通行、接送、开门或接诊。",
        scenario_rules=dict(
            strict="排除所有未标结构涉水段",
            short="单次连续交叠小于30米",
            medium="单次连续交叠最多100米",
            all="保留全部待核段",
        ),
        source=dict(
            grid_sha256=GRID,
            git=GIT,
            geojson_sha256=PUBLIC,
            road_utc=sources.STAMP,
            road_url=sources.SOURCE,
            road_sha256=sources.DIGEST,
            coverage=[dict(url=url, sha256=digest) for _, url, digest in sources.VERSIONS],
            settlements_retrieved_at=s.point_date,
            settlements_by_source=s.origin,
            retained_by_source=s.retained,
            settlement_cells=len(set(s.point_cells)),
            facilities_retrieved_at=s.facility_date,
            facilities=s.ndest,
        ),
        credits=[
            "© OpenStreetMap contributors · ODbL 1.0 · Geofabrik · https://www.openstreetmap.org/copyright",
            "GeoNames · CC BY 4.0 · https://www.geonames.org/",
            "项目既有卫生院公开资料取自百度地图及 OpenStreetMap。未导出机构坐标、名称或导航路线。",
            "Zanaga et al. · ESA WorldCover 2020 v100 and 2021 v200 · CC BY 4.0 · https://esa-worldcover.org/en/data-access",
            *[
                f"© ESA WorldCover project {y} / Contains modified Copernicus Sentinel data ({y}) processed by ESA WorldCover consortium"
                for y in (2020, 2021)
            ],
        ],
    )


def counts(cells, radius, scenario):
    """先按点核查，再按格去重。格心与同格聚落独立统计。"""

    def has(p):
        return p["access"] == "clear" and p["offset_m"] <= radius and p["routes"][scenario] is not None

    total = Counter()
    for cell in cells.values():
        if cell["status"] != "eligible":
            continue
        center = has(cell["center"])
        places = sum(has(p) for p in cell["settlements"])
        total["centers"] += center
        total["settlements"] += places
        total["settlement_cells"] += places > 0
        total["only_settlement"] += not center and places > 0
        total["both"] += center and places > 0
        total["either"] += center or places > 0
    return dict(total)


def calculate(s, roads, cover, *, check_solver=False):
    """接入点在所有场景中固定。两个方向单独按同一卫生院的列号汇合。"""
    base = graph.build(roads)
    require(base.info["vertices"] == 192420 and base.info["edges"] == 202546, "道路图规模变化")
    found = graph.nearest(base, s.xy, validate=13)
    wet = graph.access_water(found, cover)
    split = graph.split(base, found)
    network = graph.split_water(split, cover)
    access = (~wet) & (found.offset <= max(RADII))
    access[-s.ndest :] = (~wet[-s.ndest :]) & (found.offset[-s.ndest :] <= FACILITY_LIMIT)
    oi = np.flatnonzero(access[: -s.ndest])
    ti = np.flatnonzero(access[-s.ndest :]) + len(access) - s.ndest
    require(len(ti) == 13, "接入筛选后的机构数量发生变化")
    origins, targets = split.ids[oi], split.ids[ti]
    prepared = paths.prepare(network, np.r_[origins, targets])
    direct = graph.distance(found.match[oi, None], found.match[None, ti])
    n = len(s.ids)
    records = [
        dict(
            offset_m=math.ceil(x),
            access="water" if flag else "clear",
            outbound_only=[],
            routes=dict.fromkeys(paths.SCENARIOS),
        )
        for x, flag in zip(found.offset[: -s.ndest], wet[: -s.ndest], strict=True)
    ]
    prev = None
    for scenario in paths.SCENARIOS:
        out = paths.solve(prepared, scenario, origins, targets, True)
        back = paths.solve(prepared, scenario, origins, targets)
        if check_solver:
            for leg in (out, back):
                paths.verify_distances(network, scenario, origins, leg)
        matrix = np.stack([out.distance, back.distance])
        require((matrix + 1e-5 >= direct).all(), "路径比两接入点直线更短")
        require(prev is None or (matrix <= prev + 1e-5).all(), "放宽条件后最短路反而增加")
        prev = matrix
        i, j = paths.same_facility(*matrix)
        only = np.isfinite(matrix[0]).any(axis=1)
        only[i] = False
        for idx in oi[only]:
            records[idx]["outbound_only"].append(scenario)
        peaks = np.maximum(
            *[paths.replay_paths(prepared, leg, zip(i, j, strict=True), scenario) for leg in (out, back)]
        )
        for row, col, wet_m in zip(i, j, peaks, strict=True):
            max_wet = round(float(wet_m), 4)
            require(paths.within_limit(max_wet, scenario), "湿段舍入跨档")
            records[oi[row]]["routes"][scenario] = dict(
                out_m=round(float(matrix[0, row, col]), 1),
                back_m=round(float(matrix[1, row, col]), 1),
                facility_offset_m=math.ceil(found.offset[ti[col]]),
                max_wet_m=max_wet,
            )
    for k, p in zip(s.ids, records[:n], strict=True):
        s.cells[k]["center"] = p
    for k, p in zip(s.point_cells, records[n:], strict=True):
        s.cells[k]["settlements"].append(p)
    results = {str(r): {opt: counts(s.cells, r, opt) for opt in paths.SCENARIOS} for r in RADII}
    return dict(**metadata(s), eligible_facilities=len(ti), summary=results, cells=s.cells)


def serialize(evidence):
    # 每格单列，便于版本比较。元信息先写且与重放记录一起接受完整性校验。
    def compact(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))

    fields = [f"  {compact(k)}: {compact(v)}" for k, v in evidence.items() if k != "cells"]
    rows = [f"    {compact(k)}: {compact(v)}" for k, v in evidence["cells"].items()]
    return ("{\n" + ",\n".join(fields) + ',\n  "cells": {\n' + ",\n".join(rows) + "\n  }\n}\n").encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", type=Path)
    points_group = parser.add_mutually_exclusive_group()
    points_group.add_argument("--repo", type=Path, default=ROOT)
    points_group.add_argument("--snapshot", type=Path, help="含两个固定版本公开 GeoJSON 文件的目录")
    parser.add_argument("--output", type=Path, default=DATA / "duchang_route_evidence.json")
    parser.add_argument("--check-solver", action="store_true", help="用未压缩路网逐机构复核去回程矩阵")
    args = parser.parse_args()
    points = read_points(args.repo, snapshot=args.snapshot)
    roads = sources.read_roads(args.source_dir / "geofabrik" / "roads_nodes.json.gz")
    cover = sources.read_cover(args.source_dir / "worldcover" / "cover.npy")
    result = calculate(points, roads, cover, check_solver=args.check_solver)
    buf = serialize(result)
    if args.output.exists():
        require(args.output.read_bytes() == buf, "复算结果不同，未覆盖旧文件")
    else:
        with args.output.open("xb") as f:
            f.write(buf)
    print(sha256(buf).hexdigest(), result["summary"]["200"])


if __name__ == "__main__":
    main()

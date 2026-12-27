"""从固定的 Geofabrik 江西文件和 ESA WorldCover 图幅准备两份复算缓存。
不读取或导出名称、联系资料、个人位置和编辑者。成品不含站内目的地。
单独制备时需要 pyosmium 4.4 和 tifffile。路网按 ODbL 1.0 署名。
"""

from __future__ import annotations
import argparse
import gzip
import hashlib
import json
from hashlib import sha256
from pathlib import Path

import numpy as np

PBF = "jiangxi-261201.osm.pbf"
DIGEST = "efc880c4431a07f3dc763d85f8df18c5d8ea961c153aff69449652d3f6b8df51"
STAMP = "2026-12-01T20:58:13Z"
SOURCE = "https://download.geofabrik.de/asia/china/jiangxi/" + PBF
BOX = (115.65, 28.74, 117.02, 29.94)
FIELDS = (
    "highway",
    "service",
    "foot",
    "motor_vehicle",
    "motorcar",
    "vehicle",
    "access",
    "area",
    "barrier",
    "surface",
    "tracktype",
    "bridge",
    "tunnel",
    "ford",
    "construction",
    "proposed",
    "indoor",
    "ramp",
    "oneway",
    "oneway:foot",
    "oneway:vehicle",
    "oneway:motorcar",
    "oneway:motor_vehicle",
    "junction",
    "access:conditional",
    "opening_hours",
    "maxweight",
    "foot:conditional",
    "motorcar:conditional",
    "motor_vehicle:conditional",
    "vehicle:conditional",
    "oneway:conditional",
    "motorroad",
    "ice_road",
    "sidewalk",
    "foot:forward",
    "foot:backward",
    "bicycle",
    "bicycle:conditional",
    "smoothness",
    "route",
    "wheelchair",
    "seasonal",
    "winter_service",
    "toll",
    "private",
    "impassable",
    "path",
    "access:forward",
    "access:backward",
    "vehicle:forward",
    "vehicle:backward",
    "motor_vehicle:forward",
    "motor_vehicle:backward",
    "motorcar:forward",
    "motorcar:backward",
    "embankment",
    "causeway",
    "layer",
    "tunnel:conditional",
    "bridge:movable",
    "cutting",
    "sac_scale",
    "trail_visibility",
    "oneway:bicycle",
    "foot:forward:conditional",
    "foot:backward:conditional",
    "oneway:foot:conditional",
    "turn:conditional",
    "maxweight:conditional",
    "maxheight",
    "maxwidth",
    "width",
    "motor_vehicle:conditional:forward",
    "motor_vehicle:conditional:backward",
    "toll:motorcar",
    "ford:conditional",
    "access:both_ways",
)
CHECKS = (
    "locked",
    "maxwidth",
    "maxheight",
    "maxweight",
    "maxwidth:physical",
    "maxheight:physical",
    "maxlength",
    "maxaxleload",
    "private",
    "ice_road",
    "impassable",
    "seasonal",
    "access:forward",
    "access:backward",
    "foot:forward",
    "foot:backward",
    "motorcar:forward",
    "motorcar:backward",
    "motor_vehicle:forward",
    "motor_vehicle:backward",
    "vehicle:forward",
    "vehicle:backward",
    "foot:forward:conditional",
    "foot:backward:conditional",
    "oneway:foot",
    "ford:conditional",
    "motor_vehicle:conditional:forward",
    "motor_vehicle:conditional:backward",
    "oneway:conditional",
)
FIELDS = tuple(dict.fromkeys(FIELDS + CHECKS))
ATTR = "© OpenStreetMap contributors · ODbL 1.0 · Geofabrik"
LINK = "https://www.openstreetmap.org/copyright"


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def in_box(x, y):
    return BOX[0] <= x <= BOX[2] and BOX[1] <= y <= BOX[3]


def pick_tags(obj):
    # 不落盘开放式说明。存在有条件限制先记状态，不能假定旅行时有效。
    ret = {}
    for tag in obj.tags:
        if tag.k not in FIELDS:
            continue
        val = tag.v.lower().strip()
        if ":conditional" in tag.k or tag.k == "opening_hours" or len(val) > 31:
            val = "conditional"
        if not val.isascii() or (len(val) > 6 and sum(c.isdigit() for c in val) > 6):
            val = "unresolved"
        ret[tag.k] = val
    return ret


def parse(pbf):
    import osmium as om

    require(pbf.name == PBF and digest(pbf) == DIGEST, "路网文件不一致")
    with om.io.Reader(str(pbf)) as f:
        require(f.header().get("osmosis_replication_timestamp") == STAMP, "路网日期不一致")
    way_ids = set()
    nodes = {}
    ways = []
    missed = 0
    for w in (
        om.FileProcessor(str(pbf), om.osm.WAY | om.osm.NODE)
        .with_locations("sparse_mem_array")
        .with_filter(om.filter.EntityFilter(om.osm.WAY))
        .with_filter(om.filter.KeyFilter("highway"))
    ):
        if len(w.nodes) < 2:
            continue
        try:
            if not any(in_box(n.lon, n.lat) for n in w.nodes):
                continue
            pts = [(n.ref, n.lon, n.lat) for n in w.nodes]
        except om.InvalidLocationError:
            missed += 1
            continue
        way_ids.add(w.id)
        ways.append([w.id, pick_tags(w), [n[0] for n in pts]])
        for idx, x, y in pts:
            nodes[idx] = (x, y)
    limits = {}
    for o in om.FileProcessor(str(pbf), om.osm.NODE).with_filter(
        om.filter.KeyFilter(
            "barrier",
            "access",
            "ford",
            "motor_vehicle",
            "foot",
            "vehicle",
            "motorcar",
            "access:conditional",
            "motorcar:conditional",
            "foot:conditional",
            "motor_vehicle:conditional",
            "vehicle:conditional",
            "opening_hours",
            *CHECKS,
        )
    ):
        if o.id in nodes:
            limits[o.id] = pick_tags(o)
    relations = []
    for rel in om.FileProcessor(str(pbf), om.osm.RELATION).with_filter(
        om.filter.KeyFilter(
            "restriction",
            "restriction:motorcar",
            "restriction:conditional",
            "restriction:motor_vehicle",
            "restriction:foot",
            "type",
        )
    ):
        if not str(rel.tags.get("type", "")).startswith("restriction"):
            continue
        if not any(m.type == "w" and m.ref in way_ids for m in rel.members):
            continue
        tags = {
            t.k: (t.v.lower() if ":conditional" not in t.k else "conditional")
            for t in rel.tags
            if t.k
            in (
                "except",
                "type",
                "restriction",
                "restriction:motorcar",
                "restriction:motor_vehicle",
                "restriction:conditional",
                "restriction:foot",
                "restriction:vehicle",
                "restriction:bicycle",
            )
        }
        members = [[m.role if m.role in ("via", "from", "to") else "other", m.type, m.ref] for m in rel.members]
        relations.append([rel.id, tags, members])
    require(len(ways) == len(way_ids) and len(ways) > 100, "无有效道路或道路重复")
    return dict(
        attribution=ATTR,
        license=LINK,
        source=SOURCE,
        sha256=DIGEST,
        timestamp=STAMP,
        bounds=BOX,
        skipped=missed,
        nodes=nodes,
        limits=limits,
        ways=ways,
        restrictions=relations,
    )


ROOT = "https://esa-worldcover.s3.eu-central-1.amazonaws.com/"
VERSIONS = [
    (
        "20",
        ROOT + "v100/2020/map/ESA_WorldCover_10m_2020_v100_N27E114_Map.tif",
        "4cf0bf4d68d671c981f53266afe30d83ae4bcc1edc46c342e492b1cbad022c03",
    ),
    (
        "21",
        ROOT + "v200/2021/map/ESA_WorldCover_10m_2021_v200_N27E114_Map.tif",
        "69d46093251324a1b6e90b4f31411de94a9023cfde407f69776dd0daef0a95ee",
    ),
]
TILE = 1024
SCALE = 12000
# 在下载图幅内部按块取子区。保留原像元，不进行重采样。
X0, Y0 = 18 * TILE, 0
RIGHT, LOWER = 36000, 16 * TILE
SHAPE = (LOWER - Y0, RIGHT - X0)
W = 114 + X0 / SCALE
N = 30 - Y0 / SCALE
NODATA = 128


def read_tiles(path):
    import tifffile

    with tifffile.TiffFile(path) as f:
        p = f.pages[0]
        g = f.geotiff_metadata
        require(
            p.shape == (36000, 36000)
            and p.tilelength == p.tilewidth == TILE
            and p.dtype == np.uint8
            and p.nodata == 0,
            "图幅规格不符",
        )
        require(
            int(g["GeographicTypeGeoKey"]) == 4326
            and int(g["GTRasterTypeGeoKey"]) == 1
            and g["ModelTiepoint"] == [0.0, 0.0, 0.0, 114.0, 30.0, 0.0]
            and np.allclose(g["ModelPixelScale"], [1 / SCALE, 1 / SCALE, 0], atol=1e-12, rtol=0),
            "投影或仿射参数不符",
        )
        ntiles = (p.shape[1] + TILE - 1) // TILE
        fh = f.filehandle
        seen = set()
        for j in range(Y0 // TILE, (LOWER + TILE - 1) // TILE):
            for i in range(X0 // TILE, (RIGHT + TILE - 1) // TILE):
                idx = j * ntiles + i
                fh.seek(p.dataoffsets[idx])
                tile, pos, _ = p.decode(fh.read(p.databytecounts[idx]), idx)
                require(pos[2:4] == (j * TILE, i * TILE) and tile is not None, "数据块定位异常")
                r, c = j * TILE - Y0, i * TILE - X0
                h, w = min(TILE, SHAPE[0] - r), min(TILE, SHAPE[1] - c)
                require((r, c) not in seen, "重复数据块")
                seen.add((r, c))
                yield np.s_[r : r + h, c : c + w], tile[0, :h, :w, 0]


def build_cover(folder):
    code = np.zeros(SHAPE, np.uint8)
    for j, (suffix, _, expected) in enumerate(VERSIONS):
        src = folder / f"wc{suffix}.tif"
        require(digest(src) == expected, "ESA 图幅摘要异常")
        lookup = np.zeros(256, dtype=np.uint8)
        lookup[0] = NODATA
        lookup[80] = 1 << j
        lookup[50] = 4 << j
        lookup[90] = 16 << j
        if j == 0:
            lookup[10] = 64
        counts = np.zeros(256, np.int64)
        for area, tile in read_tiles(src):
            code[area] |= lookup[tile]
            counts += np.bincount(tile.ravel(), minlength=256)
        require(
            counts.sum() == code.size
            and not set(np.flatnonzero(counts)) - {0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100},
            "未知地物代码或数据范围缺失",
        )
        print(suffix, counts[0], counts[80], counts[50], counts[90], flush=True)
    require(sha256(memoryview(code)).hexdigest() == COVER_SHA, "水域分类指纹不符")
    return code


ROADS_SHA = "41208f5b0a974517dedfa289a857d22207f3ea278c32eaea3b1c7eabfe6880dd"
COVER_SHA = "eb2fc142573975a3ac6d05342359624c1ff19be1e16b3e476ad1f4650841937b"


def read_roads(src):
    blob = gzip.decompress(src.read_bytes())
    require(sha256(blob).hexdigest() == ROADS_SHA, "路网缓存与锁定版本不符")
    obj = json.loads(blob)
    require(obj["sha256"] == DIGEST and obj["timestamp"] == STAMP and not obj["skipped"], "缺失路网记录")
    return obj


def read_cover(src):
    data = np.load(src, allow_pickle=False, mmap_mode="r")
    require(
        data.shape == SHAPE
        and data.dtype == np.uint8
        and data.flags.c_contiguous
        and sha256(memoryview(data)).hexdigest() == COVER_SHA,
        "水域缓存与锁定版本不符",
    )
    return data


def prepare(folder, layer):
    if layer == "roads":
        road = parse(folder / PBF)
        blob = json.dumps(road, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        require(sha256(blob).hexdigest() == ROADS_SHA, "路网内容与锁定版本不符")
        with (folder / "roads_nodes.json.gz").open("xb") as f:
            f.write(gzip.compress(blob, compresslevel=4, mtime=0))
    else:
        require(layer == "cover", "未知层")
        cover = build_cover(folder)
        with (folder / "cover.npy").open("xb") as f:
            np.save(f, cover, allow_pickle=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layer", choices=["roads", "cover"])
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    prepare(args.folder, args.layer)

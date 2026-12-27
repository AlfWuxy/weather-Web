"""固定公共点的静态车行图，区分单向道路、接入线和历史水域。"""

from __future__ import annotations
from collections import Counter, defaultdict
from types import SimpleNamespace

import numpy as np
from scipy.spatial import cKDTree

from .route_evidence_sources import N, W, SCALE, NODATA, require


def distance(a, b):
    """广播计算球面距离，单位米，采用工作台的平均地球半径。"""
    x, y = np.moveaxis(np.deg2rad(a), -1, 0)
    u, v = np.moveaxis(np.deg2rad(b), -1, 0)
    h = np.sin((y - v) / 2) ** 2 + np.cos(y) * np.cos(v) * np.sin((x - u) / 2) ** 2
    return 12742017.6 * np.arcsin(np.sqrt(np.clip(h, 0, 1)))


LARGE = (115.68, 28.76, 116.985, 29.91)
SMALL = (115.94, 28.92, 116.72, 29.705)
DRIVE = {
    "unclassified",
    "residential",
    "living_street",
    "service",
    "tertiary",
    "secondary",
    "primary",
    "trunk",
    "tertiary_link",
    "secondary_link",
    "primary_link",
    "trunk_link",
}
YES = {"yes", "designated"}


def first(t, seq, default=None):
    return next((t[k] for k in seq if k in t), default)


def allowed(t, node=False):
    """返回两位方向掩码（正向 1、反向 2）和决策依据。未知的条件限制从严排除。"""
    keys = ("motorcar", "motor_vehicle", "vehicle", "access")
    accept = YES
    permit = first(t, keys)
    if permit is not None and permit not in accept:
        return 0, "permission"
    if any("conditional" in k for k in t) or t.get("opening_hours") is not None:
        return 0, "conditional"
    if any(
        t.get(k, "no") != "no"
        for k in (
            "private",
            "ford",
            "area",
            "seasonal",
            "impassable",
            "ice_road",
            "indoor",
            "construction",
            "proposed",
        )
    ):
        return 0, "restricted"
    if t.get("barrier", "no") != "no" and permit not in YES:
        return 0, "barrier"
    if t.get("locked", "no") != "no" or any(
        k in t
        for k in (
            "maxheight",
            "maxwidth",
            "maxweight",
            "maxheight:physical",
            "maxwidth:physical",
            "maxlength",
            "maxaxleload",
            "bridge:movable",
        )
    ):
        return 0, "constraint"
    if node:
        # 节点没有可依附的单一路段方向。存在方向限制时保守去掉关联边。
        if any(
            first(t, (f"{k}:{suffix}" for k in keys), "yes") not in accept for suffix in ("forward", "backward")
        ):
            return 0, "direction"
        return 3, "open"
    h = t["highway"]
    if t.get("service") not in (None, "alley"):
        return 0, "service_access"
    if t.get("smoothness") in ("very_bad", "horrible", "very_horrible", "impassable"):
        return 0, "surface"
    if t.get("motorroad") == "yes":
        return 0, "motorroad"
    if h not in DRIVE or t.get("surface") in {
        "unpaved",
        "dirt",
        "ground",
        "sand",
        "mud",
        "gravel",
        "wood",
        "glass",
    }:
        return 0, "class"
    implicit = "yes" if h == "motorway" or t.get("junction") == "roundabout" else "no"
    direction = first(t, ("oneway:motorcar", "oneway:motor_vehicle", "oneway:vehicle", "oneway"), implicit)
    bits = {"yes": 1, "1": 1, "true": 1, "-1": 2, "no": 3, "0": 3, "false": 3}.get(direction, 0)
    for suffix, mask in [("forward", 1), ("backward", 2)]:
        if first(t, (f"{k}:{suffix}" for k in keys), "yes") not in accept:
            bits &= 3 ^ mask
    return bits, "open" if bits else "direction"


def classify(t):
    bits, rule = allowed(t)
    kind = 0
    # 固定快照只认可已检查过的结构取值，未知标签仍按待核段处理。
    if t.get("bridge") in ("yes", "viaduct"):
        kind = 1
    elif t.get("embankment") == "yes" or t.get("causeway") == "yes":
        kind = 2
    elif t.get("tunnel") in ("yes", "culvert"):
        kind = 3
    h = t["highway"]
    snap = not (
        kind
        or h in ("motorway", "trunk")
        or h.endswith("_link")
        or t.get("motorroad") == "yes"
        or t.get("layer", "0") != "0"
        or t.get("cutting", "no") != "no"
    )
    return bits, snap, kind, rule


def blocked_nodes(data):
    bad = {int(k) for k, t in data["limits"].items() if not allowed(t, node=True)[0]}
    for _, tags, members in data["restrictions"]:
        # 此切片内均为 via 节点。排除该点所有相邻边，避免将不能确认的转弯算作可走。
        via = [(kind, ident) for role, kind, ident in members if role == "via"]
        require(len(via) == 1 and via[0][0] == "n", "发现尚不能处理的限制")
        bad.add(via[0][1])
    return bad


def in_box(p, bounds=LARGE):
    x0, y0, x1, y1 = bounds
    return x0 <= p[0] <= x1 and y0 <= p[1] <= y1


def build(data):
    info = Counter()
    nums = blocked_nodes(data)
    pts = {int(k): v for k, v in data["nodes"].items() if int(k) not in nums and in_box(v)}
    links = {}
    for way_id, t, seq in data["ways"]:
        bits, snap, kind, rule = classify(t)
        info[f"ways_{rule}"] += 1
        if not bits:
            continue
        for a, b in zip(seq, seq[1:]):
            if a not in pts or b not in pts or a == b:
                info["edge_clip_or_blocked"] += 1
                continue
            key = (a, b) if a < b else (b, a)
            direction = bits if a < b or bits == 3 else 3 ^ bits
            meta = (direction, snap, kind)
            if key in links:
                info["repeated"] += 1
                if links[key] != meta:
                    info["conflicting"] += 1
                    links[key] = None
            else:
                links[key] = meta
    keep = [e for e in sorted(links) if links[e] is not None]
    require(len(keep) > 0, "无可用边")
    meta = np.asarray([links[k] for k in keep], np.uint8)
    node_ids, uv = np.unique(np.array(keep, dtype=np.int64), return_inverse=True)
    xy = np.array([pts[int(i)] for i in node_ids])
    uv = uv.reshape(-1, 2)
    info.update(
        vertices=len(xy),
        edges=len(uv),
        accessEdges=int(meta[:, 1].sum()),
        blockedNodes=len(nums),
        singleDirectionEdges=int(np.sum(meta[:, 0] != 3)),
    )
    return SimpleNamespace(
        xy=xy, uv=uv, bits=meta[:, 0], snap=meta[:, 1].astype(bool), kind=meta[:, 2], info=dict(info)
    )


def plane(points):
    """固定本县中纬度等距圆柱投影，仅用于比较点到边的垂距。图上长度仍按经纬度算。"""
    return np.deg2rad(points - [116.3, 29.32]) * (6371008.8 * np.array([np.cos(np.deg2rad(29.32)), 1.0]))


def project(p, pa, pb):
    ab = pb - pa
    den = np.einsum("ij,ij->i", ab, ab)
    require(np.all(den > 0), "零长度边")
    frac = np.clip(np.einsum("ij,ij->i", p - pa, ab) / den, 0, 1)
    delta = p - pa - frac[:, None] * ab
    return frac, np.einsum("ij,ij->i", delta, delta)


def nearest(graph, queries, validate=0):
    """对每个请求找最近的合格边。结果与目的地、是否连通、是否跨水无关。
    以至多 50 米的采样间距召回可能的候选，逐条作垂足投影。点到最近采样的距离加
    25 米必包含最佳线段上的一个采样，最终计算用原线段，不用采样点。平局按节点号。
    """
    pts = plane(graph.xy)
    q = plane(queries)
    idx = np.flatnonzero(graph.snap)
    require(len(idx) > 0, "无可贴合边")
    a, b = pts[graph.uv[idx]].transpose(1, 0, 2)
    num = np.ceil(np.linalg.norm(b - a, axis=1) / 50).astype(int)
    require((num >= 1).all(), "零长度边")
    seg = np.repeat(np.arange(len(num)), num + 1)
    pos = np.arange(len(seg)) - (np.cumsum(num + 1) - num - 1)[seg]
    samples = a[seg] + (b[seg] - a[seg]) * (pos / num[seg])[:, None]
    tree = cKDTree(samples)
    dist = tree.query(q)[0]
    rows = tree.query_ball_point(q, dist + 25.000001)
    length = []
    pick = []
    fractions = []
    for i, ids in enumerate(rows):
        cand = np.unique(seg[ids])
        f, ss = project(q[i], a[cand], b[cand])
        k = np.argmin(ss)
        pick.append(idx[cand[k]])
        fractions.append(f[k])
        length.append(np.sqrt(ss[k]))
    pick = np.asarray(pick)
    fractions = np.asarray(fractions)
    length = np.asarray(length)
    if validate:
        for i in np.unique(np.linspace(0, len(q) - 1, validate, dtype=int)):
            require(abs(project(q[i], a, b)[1].min() ** 0.5 - length[i]) < 1e-6, "全边搜索与索引结果冲突")
    aa, bb = graph.xy[graph.uv[pick]].transpose(1, 0, 2)
    match = aa + fractions[:, None] * (bb - aa)
    snap = distance(queries, match)
    return SimpleNamespace(edge=pick, t=fractions, match=match, raw=queries, offset=snap, planar=length)


def split(graph, found):
    """同边多点依里程一起拆分。端点沿用 OSM 节点；几何重合但节点不同的桥与地面线路不相连。"""
    owner = defaultdict(dict)
    ids = []
    added = []
    m = len(graph.xy)
    for edge, t, coord in zip(found.edge, found.t, found.match, strict=True):
        a, b = graph.uv[edge]
        if t <= 1e-11:
            ids.append(a)
        elif t >= 1 - 1e-11:
            ids.append(b)
        else:
            if t not in owner[edge]:
                owner[edge][t] = m + len(added)
                added.append(coord)
            ids.append(owner[edge][t])
    keep = np.ones(len(graph.uv), bool)
    edges = []
    positions = []
    for ix, locs in owner.items():
        keep[ix] = False
        u, v = graph.uv[ix]
        chain = [u] + [locs[t] for t in sorted(locs)] + [v]
        edges.extend(zip(chain, chain[1:]))
        positions.extend([ix] * (len(chain) - 1))
    xy = np.concatenate((graph.xy, np.asarray(added).reshape(-1, 2)))
    uv = np.concatenate((graph.uv[keep], np.array(edges, dtype=int).reshape(-1, 2)))
    origin = np.concatenate((np.flatnonzero(keep), np.array(positions, dtype=int)))
    lengths = distance(xy[uv[:, 0]], xy[uv[:, 1]])
    require(np.isfinite(lengths).all() and (lengths > 0).all(), "分段出现空边")
    require(np.allclose(xy[ids], found.match, atol=1e-9, rtol=0), "贴合索引损坏")
    original = distance(graph.xy[graph.uv[:, 0]], graph.xy[graph.uv[:, 1]])
    require(np.max(np.abs(np.bincount(origin, lengths) - original)) < 0.05, "拆分后长度偏差过大")
    return SimpleNamespace(
        xy=xy,
        uv=uv,
        bits=graph.bits[origin],
        kind=graph.kind[origin],
        ids=np.array(ids),
        length=lengths,
        origin=origin,
    )


def pixel(point):
    a = np.asarray(point, float)
    require(a.shape[-1] == 2 and np.isfinite(a).all(), "无可用经纬度")
    q = (a - [W, N]) * [SCALE, -SCALE]
    # 消除小数经纬度转像元时落在整数线上的舍入误差。
    nearest = np.rint(q)
    return np.where(np.abs(q - nearest) < 1e-9, nearest, q)


def value(coords, mask):
    ij = np.floor(coords).astype(np.int64)
    x, y = ij[..., 0], ij[..., 1]
    ok = (x >= 0) & (y >= 0) & (y < mask.shape[0]) & (x < mask.shape[1])
    out = np.full(x.shape, NODATA, np.uint8)
    out[ok] = mask[y[ok], x[ok]]
    return out


def _crossings(a, b):
    lo = np.floor(np.minimum(a, b)).astype(np.int64)
    num = np.maximum(np.ceil(np.maximum(a, b)).astype(np.int64) - lo - 1, 0)
    require(np.max(num, initial=0) < 80000, "经纬度跨度异常")
    ix = np.repeat(np.arange(len(a)), num)
    start = np.cumsum(num) - num
    v = lo[ix] + 1 + np.arange(len(ix)) - start[ix]
    return ix, (v - a[ix]) / (b[ix] - a[ix])


def pixels_along(a, b, mask):
    """按像元边界切线，去掉仅触角点的舍入残余。沿像元边走时两侧都检查。"""
    ia, ta = _crossings(a[:, 0], b[:, 0])
    ib, tb = _crossings(a[:, 1], b[:, 1])
    rows = np.arange(len(a))
    k = np.r_[rows, ia, ib, rows]
    t = np.r_[np.zeros(len(a)), ta, tb, np.ones(len(a))]
    order = np.lexsort((t, k))
    k, t = k[order], t[order]
    good = (k[1:] == k[:-1]) & (np.diff(t) > 1e-12)
    i = k[:-1][good]
    fraction = np.diff(t)[good]
    require(np.allclose(np.bincount(i, fraction, minlength=len(a)), 1.0, atol=1e-9, rtol=0), "栅格线段不守恒")
    mid = ((t[1:] + t[:-1]) * 0.5)[good]
    q = a[i] + (b[i] - a[i]) * mid[:, None]
    flags = value(q, mask)
    for axis in (0, 1):
        exact = (a[:, axis] == b[:, axis]) & (a[:, axis] == np.floor(a[:, axis]))
        same = exact[i]
        if same.any():
            off = q[same].copy()
            off[:, axis] -= 0.5
            flags[same] |= value(off, mask)
    require(not np.any(flags & NODATA), "栅格覆盖不足")
    return i, fraction, (flags & 3) > 0


def access_water(found, mask):
    """只筛原点、贴路点与接入连线。已准许保留短待核段也不会放宽此条件。"""
    a, b = pixel(found.raw), pixel(found.match)
    ends = value(a, mask) | value(b, mask)
    require(not np.any(ends & NODATA), "接入端点越界")
    i, frac, wet = pixels_along(a, b, mask)
    along = np.bincount(i, frac * wet, minlength=len(a)) * found.offset
    return ((ends & 3) > 0) | (along > 1e-7)


def split_water(graph, mask):
    """把每条物理边拆为干段与未标结构涉水段。保留每一个连续段及真实方向。"""
    a, b = pixel(graph.xy)[graph.uv].transpose(1, 0, 2)
    grouped = []
    for start in range(0, len(a), 16000):
        block = slice(start, start + 16000)
        i, frac, wet = pixels_along(a[block], b[block], mask)
        i += start
        # 带桥、堤、隧道标签的路段仍待现场确认，本轮仅测没有标记的部分。
        wet &= graph.kind[i] == 0
        runs = np.flatnonzero(np.r_[True, (i[1:] != i[:-1]) | (wet[1:] != wet[:-1])])
        grouped.append((i[runs], np.add.reduceat(frac, runs), wet[runs]))
    edge, frac, wet = [np.concatenate(parts) for parts in zip(*grouped, strict=True)]
    d = graph.length[edge] * frac
    require(
        (d > 0).all() and np.allclose(np.bincount(edge, d), graph.length, atol=1e-6, rtol=0), "切分长度不一致"
    )
    uv = graph.uv[edge].copy()
    cross = np.flatnonzero(edge[1:] == edge[:-1])
    new_ids = len(graph.xy) + np.arange(len(cross))
    uv[cross, 1] = new_ids
    uv[cross + 1, 0] = new_ids
    bits = graph.bits[edge]
    forward, backward = np.flatnonzero(bits & 1), np.flatnonzero(bits & 2)
    idx = np.r_[forward, backward]
    directed = np.vstack((uv[forward], uv[backward, ::-1]))
    return SimpleNamespace(
        n=len(graph.xy) + len(cross),
        edges=directed,
        wet=wet[idx],
        length=d[idx],
        n_runs=int(wet.sum()),
        n_affected=len(np.unique(edge[wet])),
    )

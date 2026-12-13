"""用固定刻度组合都昌历史热环境与人口。只导出年龄结构和模型量的分档。"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from pathlib import Path

import numpy as np
from scipy.stats import rankdata, spearmanr

GIS = Path(__file__).resolve().parents[2] / 'static' / 'data' / 'gis'
GRID = GIS / "duchang_heat_exposure_cells.geojson"
INPUT = GIS / "duchang_aging_inputs.json"
SOURCE_HASH = {
    "grid": "c72b6d1a9ac9ba2c53bdf3ffdc1aadb14775c15ced2e156674e64be3a8a40237",
    "aspect": "5aff682e5924e9439eeafb9b8edee4db9870a6fb7d62fb7393652c2d2a875f64",
    "paired": "40097cc0119b2dce2e5738042a41ad3d1708afcfa18b2909fe6ca0abcf4ec42e",
    "night": "fa52fa9fe2b37cfa8ca8ecbfa14973a5462ae0b296dd9492ff13282f44c2173b",
}
ANCHORS = {
    "day": [29., 39.], "night": [23., 27.], "share": [5., 26.],
    "built": [0., 50.], "tree": [0., 100.], "amount": [0., 511.],
}
AXES = ("hvi_intensity", "risk_burden")
FEATURES = ("day", "night", "built", "tree", "population")
WEIGHTS = (0.2, 0.2, 0.1, 0.1, 0.4)
COLUMNS = ["cell_id", "age65_amount_band", "age65_amount_rank2", "night_lst_c",
           "night_dates", "paired_dates", "paired_day_dn_sum", "paired_night_dn_sum"]


def ensure(condition, message):
    if not condition:
        raise ValueError(message)


def verified(path, digest):
    raw = Path(path).read_bytes()
    ensure(hashlib.sha256(raw).hexdigest() == digest, "输入文件版本不符")
    return raw


def status(p):
    if not p["positive_population_support"]:
        return "no_population"
    return "water_review" if p["permanent_water_pct"] >= 50 else "eligible"


def pack(payload):
    return json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def fraction(v, key):
    low, high = ANCHORS[key]
    ensure(type(v) in (float, int) and math.isfinite(v), "输入必须是有限数")
    return max(0., min(1., (v - low) / (high - low)))


def amount_band(n):
    ensure(math.isfinite(n) and n >= 0, "人口模型量无效")
    return min(20, math.floor(20 * math.log1p(n) / math.log1p(ANCHORS["amount"][1]) + .5))


def freeze(population, pairs, night):
    """从固定的汇总证据重建。原始估计人数不写入静态文件。"""
    features = json.loads(verified(GRID, SOURCE_HASH["grid"]))["features"]
    grid = {f["id"]: f["properties"] for f in features if f["properties"]["feature_type"] == "modis_cell"}
    data = csv.DictReader(io.StringIO(verified(population, SOURCE_HASH["aspect"]).decode("utf-8-sig")))
    estimates = {}
    for r in data:
        cid = r["cell_id"]
        n = float(r["duchang_total_population_2020_estimate"])
        old = float(r["duchang_population_65plus_2020_estimate"])
        share = float(r["duchang_population_65plus_share"])
        ensure(cid in grid and cid not in estimates and math.isfinite(n) and 0 <= old <= n
               and 0 <= share <= 1 and abs(share * n - old) < 1e-7, "人口表键值或分母冲突")
        ensure((n > 0) == grid[cid]["positive_population_support"], "正值范围改变")
        if n > 0:
            ensure(round(100 * share, 4) == grid[cid]["age65_share_pct"], "年龄构成不符")
        estimates[cid] = old
    ensure(len(grid) == 2593 and set(grid) == set(estimates), "网格不完整")
    ids = [i for i, p in grid.items() if status(p) == "eligible"]
    values = json.loads(verified(night, SOURCE_HASH["night"]))["cells"]
    ensure(values["cell_id"] == list(grid), "夜间格号不对应")
    night_lookup = dict(zip(values["cell_id"], zip(values["q3_night_lst_c_mean"], values["q3_night_dates"],
                                                    strict=True), strict=True))
    snapshot = json.loads(verified(pairs, SOURCE_HASH["paired"]))
    ensure(len(ids) == 1606 and [r[0] for r in snapshot["rows"]] == ids, "两版排序范围不一致")
    order = 2 * rankdata([estimates[i] for i in ids], method="average")
    rows = []
    for r, rank in zip(snapshot["rows"], order, strict=True):
        i = r[0]
        temp, days = night_lookup[i]
        ensure(rank == r[1] and days == r[3] and round(temp, 4) == r[2], "量序或温度不一致")
        rows.append([i, amount_band(estimates[i]), *r[1:]])
    return {"schema": "duchang-age-night/1", "sources": SOURCE_HASH, "columns": COLUMNS,
            "credits": ["Ju et al. ASPECT 2020 v1 · CC BY 4.0 · doi:10.6084/m9.figshare.27323106.v1",
                        "NASA LP DAAC · MYD11A1.061 · doi:10.5067/MODIS/MYD11A1.061"],
            "rows": rows}


def _r(values):
    return rankdata(values, method="average") / len(values)


def _pair(a, b):
    # 整数排序防止本应相等的并列值因二进制舍入而拆散。
    return _r(np.rint(a * 2 * len(a)) + np.rint(b * 2 * len(b)))


def _score(components, omit=None):
    pairs = [(v, w) for v, w, name in zip(components, WEIGHTS, FEATURES, strict=True) if name != omit]
    return 100 * sum(v * w for v, w in pairs) / sum(w for _, w in pairs)


def derive(properties, verified_inputs):
    """只对固定可比范围计分。路程、颜色和缩放不得改变主分数。"""
    ids = sorted(i for i, p in properties.items() if status(p) == "eligible")
    n = len(ids)
    inputs = {row[0]: dict(zip(COLUMNS, row, strict=True)) for row in verified_inputs["rows"]}
    ensure(n == 1606 == len(inputs) == len(verified_inputs["rows"]) and set(ids) == set(inputs)
           and verified_inputs["columns"] == COLUMNS and verified_inputs["sources"] == SOURCE_HASH,
           "历史资料与当前网格没有一一对应")
    rows = [inputs[i] for i in ids]
    props = [properties[i] for i in ids]
    def term(key, values):
        return np.array([fraction(v, key) for v in values])
    day = [p["q3_lst_c_mean"] for p in props]
    night = [r["night_lst_c"] for r in rows]
    share = [p["age65_share_pct"] for p in props]
    built = [p["built_up_pct"] for p in props]
    tree = [p["tree_cover_pct"] for p in props]
    ensure(math.floor(np.quantile(night, .05)) == 23 and math.ceil(np.quantile(night, .95)) == 27,
           "夜间参照范围变更")
    for r, p in zip(rows, props, strict=True):
        ensure(0 < r["paired_dates"] <= min(p["q3_dates"], r["night_dates"])
               and 0 <= r["age65_amount_band"] <= 20 and 2 <= r["age65_amount_rank2"] <= 2 * n,
               "热环境日期或人口分档无效")
    pday = [r["paired_day_dn_sum"] * .02 / r["paired_dates"] - 273.15 for r in rows]
    pnight = [r["paired_night_dn_sum"] * .02 / r["paired_dates"] - 273.15 for r in rows]
    d, t = term("day", day), term("night", night)
    b, v = term("built", built), 1 - term("tree", tree)
    a = term("share", share)
    m = np.array([r["age65_amount_band"] / 20 for r in rows])
    ramount = np.array([r["age65_amount_rank2"] / (2*n) for r in rows])
    rheat = _pair(_r(day), _r(night))
    rsurface = _pair(_r(built), _r(-np.asarray(tree)))
    paired_heat = (term("day", pday) + term("night", pnight)) * .5
    # 固定刻度加权与旧版相对量分别保存，分辨改变尺度和改变聚合式的影响。
    _r_share = _r(share)
    records = {}
    for j, (k, r) in enumerate(zip(ids, rows, strict=True)):
        records[k] = dict(night_lst_c=night[j], night_dates=r["night_dates"], paired_dates=r["paired_dates"],
                          paired_day_c=round(pday[j], 4), paired_night_c=round(pnight[j], 4),
                          heat01=float((d[j] + t[j]) / 2), surface01=float((b[j] + v[j]) / 2),
                          paired_heat01=float(paired_heat[j]), share01=float(a[j]), amount01=float(m[j]),
                          rank_reference=[int(round(x[j] * 2 * n)) for x in (rheat, rsurface, _r_share, ramount)])
    primary = {}
    scores = {}
    stability = [{"omitted_indicator": f} for f in FEATURES]
    for axis, population in zip(AXES, (a, m), strict=True):
        components = [d, t, b, v, population]
        score = _score(components)
        scores[axis] = score
        ordered = sorted(range(n), key=lambda j: (-round(float(score[j]), 8), ids[j]))
        for position, j in enumerate(ordered, 1):
            records[ids[j]][axis + "_score"] = round(float(score[j]), 8)
            records[ids[j]][axis + "_rank_county"] = position
        for entry in stability:
            reduced = _score(components, entry["omitted_indicator"])
            entry[axis + "_spearman_rho"] = round(float(spearmanr(score, reduced).statistic), 6)
            take = sorted(range(n), key=lambda j: (-round(float(reduced[j]), 8), ids[j]))[:100]
            entry[axis + "_retained100"] = len(set(ordered[:100]) & set(take))
        primary[axis] = ordered
    summary = dict(positive_population_cells=1721, scored=n, water_review=115, no_population=872,
                   dual_axis_spearman_rho=round(float(spearmanr(*scores.values()).statistic), 6),
                   overlap={str(k): len(set(primary[AXES[0]][:k]) & set(primary[AXES[1]][:k]))
                            for k in (50, 100, 200)})
    audit = dict(evaluated_cell_count=n, by_omitted_indicator=stability)
    for axis in AXES:
        rho = [r[axis + "_spearman_rho"] for r in stability]
        audit.update({"min_" + axis + "_spearman_rho": min(rho),
                      "mean_" + axis + "_spearman_rho": round(sum(rho) / len(rho), 6)})
        summary["top10_" + axis + "_cells"] = [{"cell_id": ids[j], "score": round(float(scores[axis][j]), 4)}
                                                for j in primary[axis][:10]]
        summary[axis + "_mean"] = round(float(scores[axis].mean()), 4)
        summary[axis + "_p90"] = round(float(np.quantile(scores[axis], .90)), 4)
    return records, summary, audit


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="重建固定 2020 年年龄结构、人口分档与夜间输入")
    for key in ("population", "pairs", "night", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    with args.output.open("x", encoding="utf-8") as f:
        f.write(pack(freeze(args.population, args.pairs, args.night)) + "\n")

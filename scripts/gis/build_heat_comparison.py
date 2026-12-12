"""构建或复核工作台的历史热环境与老年人口对照。只用标准库，不连接服务或读取个体资料。

在项目根目录运行 python3 -m scripts.gis.build_heat_comparison 可用仓库内相对秩复算。
原始汇总重建须同时指定 --population、--night、--output，输出不可覆盖现有文件。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path

from .heat_comparison_model import BUDGETS, DEPTH, paired_rank, require, scenario, twice_rank

GIS = Path(__file__).resolve().parents[2] / "static" / "data" / "gis"
ARTIFACT = GIS / "duchang_heat_comparison.json"
HASHES = {
    "grid": "c72b6d1a9ac9ba2c53bdf3ffdc1aadb14775c15ced2e156674e64be3a8a40237",
    "workbench": "40d9d073b87e8f711f062ce9d2ad6ec3d748c8fe51cda1761ae266838909400b",
    "population": "5aff682e5924e9439eeafb9b8edee4db9870a6fb7d62fb7393652c2d2a875f64",
    "night": "fa52fa9fe2b37cfa8ca8ecbfa14973a5462ae0b296dd9492ff13282f44c2173b",
    "ranked_inputs": "aa46c31abc6ee117715b38eb22c578edbbf889020ffec4b25e6ad658a2b72697",
}
N = 1606


def pack(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def verified(path, name):
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == HASHES[name], "地理数据摘要不符，停止构建")
    return raw


def read_base():
    geo = json.loads(verified(GIS / "duchang_heat_exposure_cells.geojson", "grid"))
    book = json.loads(verified(GIS / "duchang_heat_risk_workbench.json", "workbench"))["cells"]
    cells = [f["properties"] for f in geo["features"] if f["properties"]["feature_type"] == "modis_cell"]
    ids = [c["cell_id"] for c in cells]
    require(len(cells) == len(set(ids)) == 2593 and ids == book["cell_id"], "全县网格不一致")
    require(sum(c["positive_population_support"] for c in cells) == 1721, "人口支持范围变化")
    mask = [c["positive_population_support"] and c["permanent_water_pct"] < 50 for c in cells]
    require(sum(mask) == N and mask == book["scored"], "评分格不一致")
    return cells, book, [i for i, use in enumerate(mask) if use]


def from_sources(cells, take, population, night):
    """同一张空间汇总表提供分子与分母。校验后只留下相对量的两倍秩。"""
    data = csv.DictReader(io.StringIO(verified(population, "population").decode("utf-8-sig")))
    amounts = {}
    for row in data:
        k = row["cell_id"]
        total = float(row["duchang_total_population_2020_estimate"])
        count = float(row["duchang_population_65plus_2020_estimate"])
        share = float(row["duchang_population_65plus_share"])
        require(k not in amounts and math.isfinite(total) and 0 <= count <= total
                and 0 <= share <= 1 and abs(share * total - count) < 1e-7, "人口汇总不一致")
        amounts[k] = (total, count, share)
    names = [q["cell_id"] for q in cells]
    require(set(names) == set(amounts), "人口格号不一致")
    for cell in cells:
        total, _, share = amounts[cell["cell_id"]]
        require((total > 0) == cell["positive_population_support"], "正人口支持信息不一致")
        if total > 0:
            require(round(share * 100, 4) == cell["age65_share_pct"], "网格占比交叉检查失败")

    values = json.loads(verified(night, "night"))["cells"]
    temp, days = values["q3_night_lst_c_mean"], values["q3_night_dates"]
    require(names == values["cell_id"] and len(names) == len(temp) == len(days), "昼夜网格不一致")
    order = twice_rank([amounts[names[i]][1] for i in take])
    return [[names[i], rank, temp[i], days[i]] for i, rank in zip(take, order, strict=True)]


def indicators(cells, book, take, rows):
    require(hashlib.sha256(pack(rows).encode()).hexdigest() == HASHES["ranked_inputs"], "派生输入摘要不同")
    require(len(rows) == len(take) == N and [c[0] for c in rows] == [cells[i]["cell_id"] for i in take],
            "派生输入网格不一致")
    require(all(type(r) is int and type(t) in (int, float) and math.isfinite(t)
                and type(d) is int and 1 <= d <= 448 for _, r, t, d in rows), "夜间观测或模型量秩缺失")
    amount = [row[1] for row in rows]
    require(twice_rank(amount) == amount, "模型量秩不是有效的平均秩")
    day = twice_rank([cells[i]["q3_lst_c_mean"] for i in take])
    share = twice_rank([cells[i]["age65_share_pct"] for i in take])
    night = twice_rank([row[2] for row in rows])
    # 站内百分位保留两位小数，半名间距大于舍入间距，可以无损还原并逐格验证。
    reference = twice_rank([book["vulnerability_pct"][i] for i in take])
    for key, column in (("hazard_pct", day), ("exposure_pct", share), ("vulnerability_pct", reference)):
        require([round(u * 50 / N, 2) for u in column] == [book[key][i] for i in take],
                "参考版秩无法唯一复核")
    check = [round(100 * (a*b*c)**(1/3) / (2*N), 1) for a, b, c in zip(day, share, reference, strict=True)]
    require(check == [book["score"][i] for i in take], "参考分无法复现")
    trees = twice_rank([-cells[i]["tree_cover_pct"] for i in take])
    built = twice_rank([cells[i]["built_up_pct"] for i in take])
    return (
        {"day": day, "night": night, "both": paired_rank(day, night)},
        {"share": share, "amount": amount},
        {"surface": paired_rank(trees, built), "reference": reference},
    )


def calculate(cells, book, take, rows):
    heat, population, environment = indicators(cells, book, take, rows)
    ids = [row[0] for row in rows]
    models = {
        f"{period}.{context}.{aim}": scenario(ids, h, p, v)
        for period, h in heat.items()
        for context, v in environment.items()
        for aim, p in population.items()
    }
    return {
        "schema": "duchang.heat-comparison.1",
        "sources_sha256": HASHES,
        "credit": [
            "Ju et al. (2024), ASPECT 2020 v1, https://doi.org/10.6084/m9.figshare.27323106.v1",
            "https://creativecommons.org/licenses/by/4.0/ · 重新聚合、筛格、转秩后比较，未列绝对人数",
            "NASA Aqua MODIS MYD11A1.061 · https://doi.org/10.5067/MODIS/MYD11A1.061",
            "夜间汇总来自 weather-Web #76 · 823f4dc01125f86edea1f2b9009c34ab1afa4c64",
            "© ESA WorldCover project 2020 / Contains modified Copernicus Sentinel data (2020) processed by ESA WorldCover consortium",
            "© OpenStreetMap contributors · https://www.openstreetmap.org/copyright",
        ],
        "settings": {"depth": DEPTH, "bounds": [0.2, 0.5], "budgets": list(BUDGETS)},
        "columns": ["cell_id", "age65_amount_rank2", "night_lst_c", "night_dates"],
        "rows": rows,
        "both_rank2": heat["both"],
        "surface_rank2": environment["surface"],
        "models": models,
    }


def serialize(out):
    # 一格一行，固定列顺序，便于逐格审阅和按字节重建。
    parts = [f'  "{k}": {pack(v)}' for k, v in out.items() if k not in ("rows", "models")]
    parts.append('  "rows": [\n' + ",\n".join("    " + pack(r) for r in out["rows"]) + "\n  ]")
    items = [f'    "{key}": {pack(model)}' for key, model in out["models"].items()]
    parts.append('  "models": {\n' + ",\n".join(items) + "\n  }")
    return ("{\n" + ",\n".join(parts) + "\n}\n").encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("population", "night", "output"):
        parser.add_argument("--" + key, type=Path)
    args = parser.parse_args()
    base = read_base()
    if any(vars(args).values()):
        if not all(vars(args).values()):
            parser.error("需要同时指定两项已核来源和新文件路径")
        rows = from_sources(base[0], base[2], args.population, args.night)
        raw = serialize(calculate(*base, rows))
        with args.output.open("xb") as f:
            f.write(raw)
    else:
        raw = ARTIFACT.read_bytes()
        rows = json.loads(raw)["rows"]
        require(serialize(calculate(*base, rows)) == raw, "仓库内对照包未通过复算")
    print(f"{len(rows)} 格，12 项对照完成。SHA-256 {hashlib.sha256(raw).hexdigest()}")


if __name__ == "__main__":
    main()

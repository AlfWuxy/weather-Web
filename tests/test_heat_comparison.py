"""都昌对照图层的离线契约。只依赖仓库内公开汇总，不访问人口原表或网络。"""
import json
import math
from itertools import product

import pytest

from scripts.gis import build_heat_comparison as source
from scripts.gis.heat_comparison_model import (
    BUDGETS, DEPTH, VERTICES, certify, paired_rank, twice_rank,
)


def test_midrank_preserves_ties_before_second_sort():
    assert twice_rank([0.0, 1, 10, 1]) == [2, 5, 8, 5]
    assert paired_rank([2, 4, 6, 8], [6, 4, 8, 2]) == [3, 3, 8, 6]
    with pytest.raises(ValueError):
        paired_rank([2, 4, 6], [2, 4])


@pytest.mark.parametrize("values", [[], [1], [0, 0], [0, True], [0, None], [0, math.nan], [0, math.inf]])
def test_rejects_unknown_or_uninformative_indicator(values):
    with pytest.raises(ValueError):
        twice_rank(values)


def test_boolean_and_impossible_ranks_are_rejected():
    with pytest.raises(ValueError):
        paired_rank([True, 4], [2, 4])
    with pytest.raises(ValueError):
        certify([(2, 2, 2), (2, 4, 4)], (1,))


def test_certification_distinguishes_exact_ties_and_switches():
    # 两格始终并列在前，切点恰好落在并列块之中时不得任意宣布必入。
    assert certify([(2, 2, 2), (5, 5, 5), (5, 5, 5)], (1, 2)) == {"1": "O??", "2": "OII"}
    # 边界上第一项权重可恰等于其余之和。只看到并列不能说已经换榜。
    assert certify([(2, 4, 4), (4, 2, 2)], (1,), depth=3) == {"1": "??"}
    rows = [(2, 4, 3), (4, 2, 3)]
    # 中心虽并列，另外两个顶点已分别严格入选和出局。
    assert certify(rows, iter([1])) == {"1": "VV"}


def test_vertex_positions_alone_do_not_certify_interior():
    # 第一格在所有顶点都第三，中心却是第四。逐对比较可避免误判为始终前三。
    rows = [(4, 4, 4), (2, 7, 7), (7, 2, 7), (7, 7, 2)]
    for a, b, c in VERTICES:
        v = [x**a * y**b * z**c for x, y, z in rows]
        assert sum(m > v[0] for m in v) == 2
    assert certify(rows, (3,))["3"][0] == "V"


def test_refinement_does_not_retract_any_proven_set():
    axes = ([3, 4, 0, 6, 7, 3, 2], [0, 4, 4, 5, 2, 3, 6], [1, 7, 5, 0, 6, 2, 4])
    rows = list(zip(*(twice_rank(c) for c in axes), strict=True))
    before = certify(rows, (2, 4), depth=0)
    result = certify(rows, (2, 4))
    for k in result:
        assert all(old == "?" or old == new for old, new in zip(before[k], result[k], strict=True))
    assert "V" in result["2"]
    for a, b in product(range(4, 11), repeat=2):
        c = 20-a-b
        if not 4 <= c <= 10:
            continue
        value = [x**a * y**b * z**c for x, y, z in rows]
        for k in result:
            for i, label in enumerate(result[k]):
                if label == "I":
                    assert sum(v >= value[i] for v in value) <= int(k)
                if label == "O":
                    assert sum(v > value[i] for v in value) >= int(k)


def test_bad_source_stops_before_parsing_or_publishing(tmp_path):
    f = tmp_path / "unverified.csv"
    f.write_bytes(b"unverified")
    with pytest.raises(ValueError, match="摘要"):
        source.verified(f, "population")
    with pytest.raises(ValueError, match="摘要"):
        source.indicators([], {}, [], [["other", 1, 11, 1]])


@pytest.fixture(scope="module")
def public_map():
    raw = source.ARTIFACT.read_bytes()
    data = json.loads(raw)
    assert raw == source.serialize(data)
    assert data["sources_sha256"] == source.HASHES
    assert data["schema"] == "duchang.heat-comparison.2"
    assert data["settings"] == {"depth": DEPTH, "bounds": [0.2, 0.5], "budgets": list(BUDGETS)}
    assert data["columns"] == ["cell_id", "age65_amount_rank2", "night_lst_c", "night_dates",
                               "paired_dates", "paired_day_dn_sum", "paired_night_dn_sum"]
    assert len(data["rows"]) == 1606
    assert len(data["models"]) == 16
    base = source.read_base()
    axes = source.indicators(*base, data["rows"])
    assert data["paired_rank2"] == axes[0]["paired"]
    assert data["both_rank2"] == axes[0]["both"]
    assert data["surface_rank2"] == axes[2]["surface"]
    return data, axes


def test_position_and_weight_codes_cover_exactly_the_scored_cells(public_map):
    d, (heat, people, surroundings) = public_map
    for period, context, aim in product(heat, surroundings, people):
        model = d["models"][f"{period}.{context}.{aim}"]
        assert set(model) == {"position", "cut", "weight_check"}
        triples = zip(heat[period], people[aim], surroundings[context], strict=True)
        products = [math.prod(row) for row in triples]
        order = sorted(range(len(products)), key=lambda i: (-products[i], d["rows"][i][0]))
        assert [model["position"][i] for i in order] == list(range(1, 1607))
        for k in BUDGETS:
            assert model["cut"][str(k)] == [k, k]
            tags = model["weight_check"][str(k)]
            assert len(tags) == 1606 and set(tags) <= set("IOV?")
            assert all(tags[i] != "O" for i in order[:k])
            assert all(tags[i] != "I" for i in order[k:])


def test_reference_is_restored_before_swapping_population_axis(public_map):
    models = public_map[0]["models"]
    top = lambda k, aim: {i for i, r in enumerate(models["day.reference." + aim]["position"]) if r <= k}
    assert [len(top(k, "share") & top(k, "amount")) for k in BUDGETS] == [7, 25, 82]


def test_common_dates_change_the_sample_without_changing_the_grid(public_map):
    d = public_map[0]
    counts = sorted(row[4] for row in d["rows"])
    assert (counts[0], counts[802], counts[803], counts[-1], sum(counts)) == (16, 31, 31, 66, 54623)
    for aim, expected in (("share", 80), ("amount", 85)):
        whole, paired = [d["models"][f"{p}.surface.{aim}"]["position"] for p in ("both", "paired")]
        assert sum(a <= 100 and b <= 100 for a, b in zip(whole, paired, strict=True)) == expected


@pytest.mark.parametrize("pair", [
    [], [0, 0, 0], [True, 15000, 15000], [2, 15000, 15000],
    [1, 7499, 15000], [1, 15000, 65536], [1, 15000.0, 15000],
])
def test_missing_common_dates_invalid_counts_or_wrong_units_stop_calculation(pair):
    with pytest.raises(ValueError, match="共同日期"):
        source.paired_temperature([["g", 2, 23.0, 3, *pair]], [{"q3_dates": 1}], [0])


@pytest.mark.manual
def test_full_rebuild_including_continuous_weight_certificates():
    raw = source.ARTIFACT.read_bytes()
    inputs = json.loads(raw)["rows"]
    assert raw == source.serialize(source.calculate(*source.read_base(), inputs))

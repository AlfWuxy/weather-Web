"""旧格心代理的出发方向、择点、时间及供需分母。真实路网另见同目录资料层测试。"""

from itertools import permutations
import json
import math
from pathlib import Path
import random
import subprocess
import sys

import pytest

from scripts import build_duchang_spatial_accessibility as proxy

ROOT = Path(__file__).resolve().parents[1]


def test_research_functions_can_be_imported_without_site_or_networkx():
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys
for key in ('config','dotenv','networkx','services.community_vulnerability_evidence'):
    sys.modules[key]=None
from scripts import build_duchang_spatial_accessibility as proxy
assert callable(proxy._compute_network_metrics_and_e2sfca)
""",
        ],
        cwd=ROOT,
        check=True,
    )


@pytest.fixture()
def nx():
    return pytest.importorskip("networkx", reason="仅旧格心代理的离线复算需要 NetworkX")


def cell(key, column, *, elevation=0.0, water=0.0, positive=True):
    return dict(
        cell_id=key,
        properties=dict(
            modis_row_0based=1,
            modis_col_0based=column,
            center_lon_wgs84=116.0 + 0.01 * column,
            center_lat_wgs84=29.4,
            built_up_pct=4.0,
            permanent_water_pct=water,
            mean_elevation_m=elevation,
            positive_population_support=positive,
        ),
    )


def target(key):
    return dict(id="f" + key, name=key, cell_id=key, capacity_weight=1.0)


def compute(cells, targets):
    return proxy._compute_network_metrics_and_e2sfca(cells, targets, *proxy._build_road_proxy_graph(cells))


def test_signed_slope_and_reverse_dijkstra(nx):
    cells = [cell("A", 1), cell("B", 2, elevation=48.0)]
    graph, _, _ = proxy._build_road_proxy_graph(cells)
    assert graph.is_directed() and graph.number_of_edges() == 2
    up, down = graph["A"]["B"], graph["B"]["A"]
    assert up["signed_slope"] == -down["signed_slope"] > 0
    assert up["walk_min"] > down["walk_min"]
    assert up["drive_min"] == down["drive_min"]
    assert up["ebike_min"] == down["ebike_min"]
    entries, _ = compute(cells, [target("B")])
    assert entries["A"]["nearest_facility_walk_min"] == round(up["walk_min"], 3)
    opposite, _ = compute(cells, [target("A")])
    assert opposite["B"]["nearest_facility_walk_min"] == round(down["walk_min"], 3)
    assert compute(cells[::-1], [target("A")])[0] == opposite


def test_independent_modes_can_take_different_paths_and_different_targets(nx):
    # 单向小图显式指定成本，走到同一目标的最优三种路径各不相同。
    cells = [cell(key, i) for i, key in enumerate("ABCDE")]
    props = {c["cell_id"]: c["properties"] for c in cells}
    graph = nx.DiGraph()
    for u, v, car, bike, walk in (
        ("A", "B", 1, 15, 30),
        ("A", "C", 5, 2, 12),
        ("C", "B", 5, 3, 15),
        ("A", "D", 7, 5, 4),
        ("D", "B", 6, 6, 6),
        ("A", "E", 2, 4, 8),
    ):
        graph.add_edge(u, v, drive_min=car, ebike_min=bike, walk_min=walk, dist_km=1.0)
    result, _ = proxy._compute_network_metrics_and_e2sfca(
        cells, [target("B"), target("E")], graph, props, set(graph)
    )
    a = result["A"]
    assert a["nearest_facility_id"] == "fB"
    assert a["nearest_facility_drive_min"] == 1
    assert a["nearest_facility_ebike_min"] == 5
    assert a["nearest_facility_walk_min"] == 10
    assert a["network_distance_km"] == 1.0
    assert a["fastest_by_mode"]["ebike"] == dict(facility_id="fE", facility_name="E", minutes=4.0)
    assert a["fastest_by_mode"]["walk"] == dict(facility_id="fE", facility_name="E", minutes=8.0)
    assert "fE" not in result["B"]["facility_drive_times"]


def test_water_is_not_a_shore_connector_and_nonpositive_cells_are_not_demand(nx):
    cells = [
        cell("A", 1),
        cell("B", 2, water=50.0),
        cell("C", 3, water=99.6),
        cell("D", 4),
        cell("E", 5, positive=False),
        cell("F", 6),
    ]
    graph, _, _ = proxy._build_road_proxy_graph(cells)
    assert set(graph) == {"A", "D", "E", "F"}
    rows, summary = compute(cells, [target("F")])
    assert rows["A"]["access_mode"] == "proxy_disconnected"
    assert rows["B"]["access_mode"] == rows["C"]["access_mode"] == "water_review"
    assert rows["D"]["reachable"] and rows["E"]["reachable"]
    assert summary["positive_population_cells_water_isolated"] == 2
    assert summary["positive_population_cells_disconnected"] == 1
    for key in ("A", "B", "C", "E"):
        assert rows[key]["population_density_proxy"] is None
        assert rows[key]["e2sfca_score"] is None and rows[key]["e2sfca_raw"] is None
    for key in ("A", "B", "C"):
        assert not rows[key]["reachable"] and rows[key]["nearest_facility_drive_min"] is None
        assert not rows[key]["fastest_by_mode"]
    alone, _ = compute(cells[3:], [target("F")])
    assert alone["D"] == rows["D"] and alone["F"] == rows["F"]
    with pytest.raises(ValueError):
        compute(cells, [target("B")])


def test_ties_and_disconnected_component_with_its_own_target(nx):
    cells = [cell("A", 0), cell("B", 1), cell("C", 2), cell("D", 7)]
    ref, stats = compute(cells, [target("A"), target("C"), target("D")])
    assert ref["D"]["nearest_facility_drive_min"] == 0.0
    assert stats["main_connected_component_nodes"] == 3
    for order in permutations([target("A"), target("C"), target("D")]):
        assert compute(cells[::-1], order) == (ref, stats)


def test_missing_or_ambiguous_inputs_are_not_given_default_costs(nx):
    with pytest.raises(ValueError):
        proxy._build_road_proxy_graph([cell("A", 1), cell("B", 1)])
    with pytest.raises(ValueError):
        proxy._build_road_proxy_graph([cell("A", 1, water=math.nan)])
    cells = [cell("A", 1), cell("B", 2)]
    g, props, main = proxy._build_road_proxy_graph(cells)
    del g["A"]["B"]["walk_min"]
    with pytest.raises(ValueError):
        proxy._compute_network_metrics_and_e2sfca(cells, [target("B")], g, props, main)
    with pytest.raises(ValueError):
        compute(cells, [])


def test_frozen_grid_is_permutation_invariant_and_conserves_supply(nx):
    features = json.loads(proxy.DEFAULT_GEOJSON_PATH.read_text(encoding="utf-8"))["features"][1:]
    cells = [dict(cell_id=f["properties"]["cell_id"], properties=f["properties"]) for f in features]
    sites = json.loads(proxy.DEFAULT_FACILITIES_OUT.read_text(encoding="utf-8"))["facilities"]
    assert len(sites) == 7 and len(cells) == 2593
    rows, summary = compute(cells, sites)
    assert summary["reference_only"] and summary["graph_directed"]
    assert summary["graph_land_nodes"] == 1967 and summary["graph_edges"] == 13934
    assert summary["positive_population_cells_reachable"] == 1602
    assert summary["positive_population_cells_disconnected"] == 4
    assert summary["positive_population_cells_water_isolated"] == 115
    assert rows["h28v06-r0099-c0198"]["access_mode"] == "water_review"
    scored = [r for r in rows.values() if r["e2sfca_raw"] is not None]
    assert len(scored) == 1602
    assert sum(r["fastest_by_mode"]["walk"]["facility_id"] != r["nearest_facility_id"] for r in scored) == 46
    assert sum(r["fastest_by_mode"]["ebike"]["facility_id"] != r["nearest_facility_id"] for r in scored) == 19
    captured = math.fsum(r["population_density_proxy"] * r["e2sfca_raw"] / 1000 for r in scored)
    assert captured == pytest.approx(sum(s["capacity_weight"] for s in sites), abs=1e-5)
    assert compute(cells[::-1], sites[::-1]) == (rows, summary)
    rng = random.Random(39)
    rng.shuffle(cells)
    rng.shuffle(sites)
    assert compute(cells, sites) == (rows, summary)

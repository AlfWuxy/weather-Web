"""路网资料的离线合约。小图都是算法边界测试，不作为公开资料的替补。"""

from collections import Counter
from hashlib import sha256
import json
import math
from types import SimpleNamespace

import numpy as np
import pytest

from scripts.gis import route_evidence as evidence
from scripts.gis import route_evidence_graph as roads
from scripts.gis import route_evidence_paths as paths
from scripts.gis import route_evidence_sources as src


SNAPSHOT = "7831c4e48030b3bc821383103440f6bf80be20fb63320bc1e0990347e1026d47"


def network(rows):
    pairs = np.array([(a, b) for a, b, _, _ in rows], int)
    return SimpleNamespace(
        n=int(pairs.max()) + 1,
        edges=pairs,
        length=np.array([d for _, _, d, _ in rows], float),
        wet=np.array([flag for *_, flag in rows], bool),
    )


def result(net, scenario, start=0, goal=2, reverse=False):
    # 正图从起点展开，反图从终点展开。两种结果应一致。
    if reverse:
        start, goal = goal, start
    origins = np.array([goal])
    targets = np.array([start])
    state = paths.prepare(net, np.r_[origins, targets])
    solution = paths.solve(state, scenario, origins, targets, reverse)
    paths.verify_distances(net, scenario, origins, solution)
    d = solution.distance[0, 0]
    if not math.isfinite(d):
        return None
    return d, paths.replay_paths(state, solution, [(0, 0)], scenario)[0]


@pytest.mark.parametrize(
    "first,second,opt,ok",
    [
        (1.0, 1.0, "strict", False),
        (10.0, 19.999, "short", True),
        (10.0, 20.0, "short", False),
        (15.0, 16.0, "short", False),
        (40.0, 60.0, "medium", True),
        (40.0, 60.001, "medium", False),
        (101.0, 102.0, "all", True),
    ],
)
def test_not_reset_at_a_road_node(first, second, opt, ok):
    # 1 号节点旁存在一条普通道路，不能仅经过节点就把连续长度清零。
    net = network([(0, 1, first, 1), (1, 2, second, 1), (1, 3, 2.0, 0)])
    for reverse in (False, True):
        actual = result(net, opt, reverse=reverse)
        assert actual == ((first + second, first + second) if ok else None)


def test_unavailable_arc_is_rerouted_and_back_is_separate():
    net = network([(0, 1, 22, 1), (1, 2, 15, 1), (0, 3, 51, 0), (3, 2, 20, 0), (2, 0, 40, 0)])
    assert result(net, "strict") == result(net, "short") == result(net, "short", reverse=True) == (71, 0)
    assert result(net, "medium") == result(net, "all", reverse=True) == (37, 37)
    assert result(net, "short", 2, 0) == (40, 0)


def test_a_spur_cannot_fabricate_a_clear_crossing():
    net = network([(0, 1, 22, 1), (1, 2, 15, 1), (1, 3, 2, 0), (3, 1, 2, 0)])
    with pytest.raises(ValueError, match="绕圈"):
        result(net, "short")


def test_direction_and_structure():
    main = {"highway": "residential"}
    assert roads.allowed({**main, "oneway": "yes"})[0] == 1
    assert roads.allowed({**main, "oneway": "-1"})[0] == 2
    assert roads.allowed({**main, "oneway": "unknown"})[0] == 0
    assert roads.allowed({**main, "access:conditional": "conditional"})[0] == 0
    assert roads.allowed({**main, "motor_vehicle:backward": "no"})[0] == 1
    assert roads.classify({**main, "bridge": "unknown"})[2] == 0
    assert roads.classify({**main, "bridge": "yes"})[1:3] == (False, 1)
    assert roads.blocked_nodes({"limits": {}, "restrictions": [[1, {}, [["via", "n", 8]]]]}) == {8}
    assert result(network([(2, 1, 10, 0), (1, 0, 10, 0)]), "all") is None


def coordinates(points):
    return np.asarray(points, dtype=float) / [src.SCALE, -src.SCALE] + [src.W, src.N]


def test_separate_wet_runs_within_one_edge():
    # 一条边上有两次交叠，每次 25 米，中间恢复普通路段。两次不能直接相加。
    mask = np.array([[0, 1, 0, 2, 0]], np.uint8)
    base = SimpleNamespace(
        xy=coordinates([[0.5, 0.5], [4.5, 0.5]]),
        uv=np.array([[0, 1]]),
        bits=np.array([1]),
        kind=np.array([0]),
        length=np.array([100.0]),
    )
    net = roads.split_water(base, mask)
    assert net.n_affected == 1 and net.n_runs == 2
    assert result(net, "strict", 0, 1) is None
    assert result(net, "short", 0, 1) == pytest.approx((100.0, 25.0))
    assert result(net, "all", 1, 0) is None
    base.kind[0] = 1
    assert result(roads.split_water(base, mask), "strict", 0, 1) == (100.0, 0.0)


def test_raster_edge_corner_connector_and_nodata():
    mask = np.array([[0, 1], [0, 0]], np.uint8)

    # 对角线仅擦到右上角像元的角点。整段沿像元边界时须检查两侧。
    def wet(a, b):
        _, _, flags = roads.pixels_along(np.array([a]), np.array([b]), mask)
        return flags.any()

    assert not wet([0.5, 0.5], [1.5, 1.5])
    assert wet([1.0, 0.2], [1.0, 0.7])
    assert wet([1.0, 0.7], [1.0, 0.2])
    with pytest.raises(ValueError, match="覆盖不足"):
        wet([-0.5, 0.2], [0.8, 0.2])
    test_point = SimpleNamespace(
        raw=coordinates([[0.4, 0.5]]), match=coordinates([[1.6, 1.5]]), offset=np.array([15.0])
    )
    mask[0, 0] = 2
    assert roads.access_water(test_point, mask).item()
    mask[0, 0] = src.NODATA
    with pytest.raises(ValueError, match="越界"):
        roads.access_water(test_point, mask)


def test_same_facility_requires_both_directions_and_rejects_invalid_values():
    inf = math.inf
    a = np.asarray([[1, 3], [1, inf], [inf, inf]])
    b = np.asarray([[7, 2], [inf, 2], [2, inf]])
    rows, cols = paths.same_facility(a, b)
    assert rows.tolist() == [0] and cols.tolist() == [1]
    with pytest.raises(ValueError, match="并列"):
        paths.same_facility(np.array([[1, 2]]), np.array([[2, 1]]))
    for bad in [math.nan, -0.1, 1e308]:
        with pytest.raises(ValueError):
            paths.same_facility(np.array([[bad]]), np.array([[bad]]))
    with pytest.raises(ValueError):
        paths.within_limit(math.nan, "all")


def test_shared_vertex_and_edge_tie_breaker():
    a = np.asarray([[0, 0], [1, 0], [1, 1], [0, 1]])
    rings = np.asarray([a + [1, 0], a])
    for point in ([1.0, 1.0], [1.0, 0.5]):
        assert evidence.locate(rings, point, ["b", "a"]) == "a"
    assert evidence.locate(rings, [0.9, 0.5], ["a", "b"]) == "b"
    assert evidence.locate(rings, [7.0, 2.0], ["a", "b"]) is None


def test_random_directed_graph_distances_against_uncompressed_solver():
    rng = np.random.default_rng(72045)
    for _ in range(15):
        edges = [
            (u, v, float(rng.integers(1, 66)), bool(rng.integers(2)))
            for u in range(8)
            for v in range(8)
            if u != v and rng.random() < 0.35
        ]
        net = network(edges)
        ids = np.arange(net.n)
        graph = paths.prepare(net, ids)
        prev = None
        for scenario in paths.SCENARIOS:
            forward = paths.solve(graph, scenario, ids, ids)
            backward = paths.solve(graph, scenario, ids, ids, True)
            paths.verify_distances(net, scenario, ids, forward)
            assert np.array_equal(forward.distance, backward.distance.T)
            if prev is not None:
                assert (forward.distance <= prev).all()
            prev = forward.distance


def test_reject_changed_inputs_even_if_the_json_parses():
    with pytest.raises(ValueError, match="版本不一致"):
        evidence.pinned(b"{}", evidence.GRID)
    with pytest.raises(ValueError, match="输入"):
        evidence.public_points(evidence.ROOT, "not-a-public-layer")


def test_checked_in_layer_has_closed_fields_and_fixed_geography():
    raw = (evidence.DATA / "duchang_route_evidence.json").read_bytes()
    assert sha256(raw).hexdigest() == SNAPSHOT
    data = json.loads(raw)
    assert evidence.serialize(data) == raw
    assert data["schema"] == "duchang-route-evidence/v1"
    assert data["scenarios"] == ["strict", "short", "medium", "all"]
    assert data["eligible_facilities"] == 13 and data["source"]["facilities"] == 19
    assert data["source"]["retained_by_source"] == {"geonames": 385, "osm": 54}
    assert data["source"]["road_utc"] == "2026-12-01T20:58:13Z"
    assert "ODbL" in str(data["credits"]) and "GeoNames" in str(data["credits"])
    grid = evidence.pinned((evidence.DATA / "duchang_heat_exposure_cells.geojson").read_bytes(), evidence.GRID)
    cells = data["cells"]
    assert len(cells) == 2593
    assert Counter(c["status"] for c in cells.values()) == {
        "no_population": 872,
        "water_review": 115,
        "eligible": 1606,
    }
    assert sum(bool(c["settlements"]) for c in cells.values()) == 391
    assert sum(len(c["settlements"]) for c in cells.values()) == 439
    for f in grid["features"][1:]:
        p = f["properties"]
        cell = cells[p["cell_id"]]
        assert set(cell) == {"center", "settlements", "status"}
        if not p["positive_population_support"] or p["permanent_water_pct"] >= 50:
            assert cell["center"] is None and cell["settlements"] == []
            assert cell["status"] == ("water_review" if p["positive_population_support"] else "no_population")
            continue
        assert cell["status"] == "eligible"
        for point in [cell["center"], *cell["settlements"]]:
            assert set(point) == {"offset_m", "access", "outbound_only", "routes"}
            assert point["access"] in {"clear", "water"}
            assert type(point["offset_m"]) is int and point["offset_m"] >= 0
            assert list(point["routes"]) == data["scenarios"]
            assert set(point["outbound_only"]) <= set(data["scenarios"])
            prev = math.inf
            for opt, r in point["routes"].items():
                if r is None:
                    assert math.isinf(prev)
                    continue
                assert opt not in point["outbound_only"]
                assert point["access"] == "clear" and point["offset_m"] <= 500
                assert set(r) == {"out_m", "back_m", "facility_offset_m", "max_wet_m"}
                assert all(math.isfinite(x) and x >= 0 for x in r.values())
                assert r["facility_offset_m"] <= 200 and paths.within_limit(r["max_wet_m"], opt)
                current = r["out_m"] + r["back_m"]
                assert current <= prev + 0.2
                prev = current
    for r in [100, 200, 250, 500]:
        for opt in data["scenarios"]:
            assert data["summary"][str(r)][opt] == evidence.counts(cells, r, opt)
    table = data["summary"]["200"]
    assert [table[k]["centers"] for k in data["scenarios"]] == [326, 337, 339, 339]
    assert [table[k]["settlements"] for k in data["scenarios"]] == [215, 226, 231, 231]
    assert table["strict"]["only_settlement"] == 81 and table["strict"]["either"] == 407
    coincident = cells["h28v06-r0054-c0159"]["center"]
    assert coincident["offset_m"] == 487 and coincident["routes"]["strict"]["out_m"] == 0


def test_public_point_snapshot_requires_both_fixed_name_and_exact_bytes(tmp_path, monkeypatch):
    from hashlib import sha256

    def no_git(*args, **kwargs):
        pytest.fail("离线快照不得另查 Git 或网络")

    monkeypatch.setattr(evidence.subprocess, 'check_output', no_git)
    blob = b'{"features":[]}'
    test = tmp_path / 'duchang_settlements.geojson'
    with pytest.raises(ValueError, match="缺失"):
        evidence.public_points(None, 'settlements', snapshot=tmp_path)
    test.write_bytes(blob)
    with pytest.raises(ValueError, match="版本不一致"):
        evidence.public_points(None, 'settlements', snapshot=tmp_path)
    monkeypatch.setitem(evidence.PUBLIC, 'settlements', sha256(blob).hexdigest())
    assert evidence.public_points(None, 'settlements', snapshot=tmp_path) == {'features': []}
    test.write_bytes(blob + b' ')
    with pytest.raises(ValueError, match="版本不一致"):
        evidence.public_points(None, 'settlements', snapshot=tmp_path)

"""同一发布中，工作台网格和点位目录应当使用同一版几何与等级。"""
import json
import os
from pathlib import Path

import pytest

from services import heat_risk_grid as grid
from services import heat_risk_poi_service as poi
from services import heat_risk_workbench_service as workbench


def _publish(root, cell, level):
    square = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}
    geometry = {"features": [
        {"properties": {"feature_type": "study_boundary"}, "geometry": square},
        {"properties": {"feature_type": "modis_cell", "cell_id": cell}, "geometry": square},
    ]}
    data = {
        "townships": {"features": []}, "facilities": [],
        "metadata": {"daily": {"hot_night_tmin_c": 20 + level}, "action_cards": {}},
        "cells": {"cell_id": [cell], "level": [level], "score": [0.5], "facility_km": [1], "gi_bin": [0]},
    }
    for filename, payload in ((grid.CELLS_GEOJSON_FILENAME, geometry), (grid.WORKBENCH_FILENAME, data)):
        path = root / "static" / filename
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(path, (1700000000, 1700000000))


def _point():
    return poi._match_point(0.5, 0.5, grid.current_grid_files())


@pytest.mark.parametrize("mode", ["resize", "switch", "rewrite", "replace"])
def test_grid_and_point_caches_follow_releases_with_a_fixed_mtime(tmp_path, monkeypatch, mode):
    if mode == "rewrite":
        # 模拟不提供可靠变更时间的文件系统，即使大小与 mtime 不变也要比较内容。
        monkeypatch.setattr(grid, "HAS_STAT_CHANGE_TIME", False)
    first = tmp_path / "first"
    monkeypatch.setattr(grid, "PROJECT_ROOT", first)
    _publish(first, "A", 2)
    point = _point()
    assert (point["cell_id"], point["static_level"]) == ("A", 2)
    assert _point() is point
    assert grid.load_workbench() is grid.load_workbench()

    root = tmp_path / "second" if mode == "switch" else first
    cell = "new-cell" if mode == "resize" else "B"
    monkeypatch.setattr(grid, "PROJECT_ROOT", root)
    if mode == "replace":
        for filename in (grid.CELLS_GEOJSON_FILENAME, grid.WORKBENCH_FILENAME):
            path = grid.static_asset_path(filename)
            path.rename(path.with_suffix(".previous"))
    _publish(root, cell, 3)
    assert grid.load_workbench()["cells"]["level"] == [3]
    assert grid.locate_cell(0.5, 0.5) == cell
    revised = _point()
    assert (revised["cell_id"], revised["static_level"]) == (cell, 3)
    assert _point() is revised


def test_missing_grid_file_cannot_reuse_a_previous_rating(tmp_path, monkeypatch):
    monkeypatch.setattr(grid, "PROJECT_ROOT", tmp_path)
    _publish(tmp_path, "A", 2)
    assert _point()["static_level"] == 2
    grid.static_asset_path(grid.WORKBENCH_FILENAME).rename(tmp_path / "withdrawn.json")
    with pytest.raises(FileNotFoundError):
        _point()


def test_point_batch_parses_boundary_and_cells_once_from_the_same_file(tmp_path, monkeypatch):
    monkeypatch.setattr(grid, "PROJECT_ROOT", tmp_path)
    _publish(tmp_path, "A", 2)
    reads = []
    monkeypatch.setattr(grid, "HAS_STAT_CHANGE_TIME", True)
    original_open = Path.open

    def record_read(path, *args, **kwargs):
        if path == grid.static_asset_path(grid.CELLS_GEOJSON_FILENAME):
            reads.append(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", record_read)
    signature = grid.current_grid_files()
    for coordinate in (0.2, 0.5, 0.8):
        point = poi._match_point(coordinate, coordinate, signature)
        assert (point["cell_id"], point["static_level"]) == ("A", 2)
    assert len(reads) == 1


@pytest.mark.parametrize("change_time", [False, True])
def test_cold_cache_cannot_associate_a_replacement_with_an_old_signature(tmp_path, monkeypatch, change_time):
    monkeypatch.setattr(grid, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(grid, "HAS_STAT_CHANGE_TIME", change_time)
    _publish(tmp_path, "A", 2)
    original = grid.current_grid_files()
    path = grid.static_asset_path(grid.WORKBENCH_FILENAME)
    backup = path.rename(tmp_path / "original.json")
    changed = json.loads(backup.read_text(encoding="utf-8"))
    changed["cells"]["level"] = [4]
    path.write_text(json.dumps(changed), encoding="utf-8")

    with pytest.raises(OSError):
        poi._match_point(0.2, 0.2, original)
    assert _point()["static_level"] == 4
    backup.replace(path)
    assert poi._match_point(0.8, 0.8, grid.current_grid_files())["static_level"] == 2
    assert grid.load_workbench()["cells"]["level"] == [2]


def test_one_daily_response_uses_one_version_across_the_publishing_boundary(app, tmp_path, monkeypatch):
    from services import heat_risk_workbench_forecast as forecast

    monkeypatch.setattr(grid, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(grid, "HAS_STAT_CHANGE_TIME", False)
    monkeypatch.setitem(app.config, "COMMUNITY_COORDS_GCJ", {"旧村": grid.wgs84_to_gcj02(0.2, 0.2)})
    monkeypatch.setattr(forecast, "get_workbench_forecast", lambda _: ([], "unavailable", "", ""))
    _publish(tmp_path, "A", 2)

    def catalog(settlements, resources, inventory, signature):
        point = poi._match_point(0.8, 0.8, signature)
        village = dict(point, id="new", name="目录村", lon_wgs84=0.8, lat_wgs84=0.8)
        return [village], [], [], [], {}

    monkeypatch.setattr(poi, "_static_catalog", catalog)
    original = workbench.village_points

    def publish_after_legacy(*args, **kwargs):
        points = original(*args, **kwargs)
        _publish(tmp_path, "A", 4)
        return points

    monkeypatch.setattr(workbench, "village_points", publish_after_legacy)
    with app.app_context():
        first = workbench.daily_payload_for_request()
        second = workbench.daily_payload_for_request()

    for result, expected in ((first, 2), (second, 4)):
        assert [point["static_level"] for point in result["villages"]] == [expected, expected]
        assert result["hot_night_tmin_c"] == 20 + expected

# -*- coding: utf-8 -*-
"""热风险医生工作台：回滚开关、逐日分级、风险分数据与坐标换算回归测试。"""

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

from services.heat_risk_workbench_service import (
    build_workbench_data,
    classify_daily_hazard,
    combine_daily_level,
    gcj02_to_wgs84,
    gis_ui_mode,
    haversine_km,
    rank_villages,
    wgs84_to_gcj02,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKBENCH_PATH = PROJECT_ROOT / "static/data/gis/duchang_heat_risk_workbench.json"
CELLS_PATH = PROJECT_ROOT / "static/data/gis/duchang_heat_exposure_cells.geojson"
TOWNSHIPS_PATH = PROJECT_ROOT / "data/gis/duchang_townships_osm.geojson"
CLIMATE_PATH = PROJECT_ROOT / "data/raw/逐日数据.csv"


def _workbench():
    return json.loads(WORKBENCH_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 页面与回滚开关
# ---------------------------------------------------------------------------

def test_workbench_is_default_view(authenticated_client):
    response = authenticated_client.get("/heat-exposure-gis")
    assert response.status_code == 200
    html = response.get_data(as_text=True)

    assert 'id="heatRiskWorkbench"' in html
    assert "风险暂不可判定" in html
    assert "巡访优先清单" in html
    assert "/static/data/gis/duchang_heat_risk_workbench.json?v=" in html
    assert "/static/data/gis/duchang_heat_exposure_cells.geojson?v=" in html
    assert 'data-daily-url="/heat-exposure-gis/daily.json"' in html
    assert 'data-tianditu-key=""' in html
    assert "/heat-exposure-gis?ui=legacy" in html
    assert "/static/js/heat-risk-workbench.js?v=" in html
    assert "/static/css/heat-risk-workbench.css?v=" in html
    assert "/static/vendor/leaflet/dist/leaflet.js" in html
    assert "unpkg.com" not in html
    for key in ("gis_risk_score", "gis_daily_level", "gis_hotspot", "gis_rank_stability", "gis_bivariate", "gis_facility_access"):
        assert f'data-metric-info="{key}"' in html


def test_legacy_view_available_by_query(authenticated_client):
    html = authenticated_client.get("/heat-exposure-gis?ui=legacy").get_data(as_text=True)
    assert 'id="heatExposureGisApp"' in html
    assert 'id="heatRiskWorkbench"' not in html


def test_legacy_view_available_by_config(app, authenticated_client):
    app.config["HEAT_EXPOSURE_GIS_UI"] = "legacy"
    html = authenticated_client.get("/heat-exposure-gis").get_data(as_text=True)
    assert 'id="heatExposureGisApp"' in html

    html = authenticated_client.get("/heat-exposure-gis?ui=workbench").get_data(as_text=True)
    assert 'id="heatRiskWorkbench"' in html


@pytest.mark.parametrize(
    ("args", "config", "expected"),
    [
        ({}, {}, "workbench"),
        ({}, {"HEAT_EXPOSURE_GIS_UI": "legacy"}, "legacy"),
        ({}, {"HEAT_EXPOSURE_GIS_UI": "LEGACY"}, "legacy"),
        ({}, {"HEAT_EXPOSURE_GIS_UI": "unknown"}, "workbench"),
        ({"ui": "legacy"}, {}, "legacy"),
        ({"ui": "workbench"}, {"HEAT_EXPOSURE_GIS_UI": "legacy"}, "workbench"),
        ({"ui": "bogus"}, {"HEAT_EXPOSURE_GIS_UI": "legacy"}, "legacy"),
    ],
)
def test_gis_ui_mode_switch(args, config, expected):
    assert gis_ui_mode(args, config) == expected


def test_tianditu_key_is_passed_to_page(app, authenticated_client):
    app.config["TIANDITU_TK"] = "browser-key-123"
    html = authenticated_client.get("/heat-exposure-gis").get_data(as_text=True)
    assert 'data-tianditu-key="browser-key-123"' in html


def test_daily_api_requires_login(client):
    response = client.get("/heat-exposure-gis/daily.json", follow_redirects=False)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_daily_api_respects_feature_flag(app, authenticated_client):
    app.config["FEATURE_HEAT_EXPOSURE_GIS"] = False
    assert authenticated_client.get("/heat-exposure-gis/daily.json").status_code == 404


def test_daily_api_payload_in_demo_mode(authenticated_client):
    response = authenticated_client.get("/heat-exposure-gis/daily.json")
    assert response.status_code == 200
    payload = response.get_json()

    assert payload["forecast_source"] == "演示数据"
    assert payload["forecast_status"] == "demo"
    assert payload["hot_night_tmin_c"] == 26.5
    assert len(payload["days"]) == 7
    # 演示天气：最高 39 °C、最低 29 °C → 基础 3 级，热夜上调为 4 级。
    assert payload["days"][0]["base_level"] == 3
    assert payload["days"][0]["level"] == 4
    assert payload["days"][0]["hot_night"] is True
    assert len(payload["villages"]) >= 16
    legacy = [v for v in payload["villages"] if v["id"].startswith("legacy-village:")]
    assert len(legacy) == 16 and all(v["cell_id"] for v in legacy)
    assert len(payload["poi_coverage"]) == 24
    assert len(payload["priority"]) == 7
    assert len(payload["priority"][0]["villages"]) == 5
    assert set(payload["action_cards"]) == {"0", "1", "2", "3", "4"}


# ---------------------------------------------------------------------------
# 逐日分级与矩阵
# ---------------------------------------------------------------------------

def _days(*pairs):
    return [{"forecast_date": f"2026-07-{i + 1:02d}", "temperature_max": hi, "temperature_min": lo} for i, (hi, lo) in enumerate(pairs)]


@pytest.mark.parametrize(
    ("tmax", "expected"),
    [(None, None), (32.9, 0), (33.0, 1), (34.9, 1), (35.0, 2), (36.9, 2), (37.0, 3), (39.9, 3), (40.0, 4)],
)
def test_base_hazard_thresholds(tmax, expected):
    day = classify_daily_hazard([{"temperature_max": tmax, "temperature_min": 20}], hot_night_tmin_c=26.5)[0]
    assert day["base_level"] == expected
    assert day["level"] == expected


def test_hot_night_escalates_one_level_only_when_hot():
    days = classify_daily_hazard(_days((34, 27), (30, 27)), hot_night_tmin_c=26.5)
    assert days[0]["level"] == 2 and days[0]["escalated"] and days[0]["hot_night"]
    assert days[1]["level"] == 0 and not days[1]["escalated"]


def test_heatwave_escalates_from_third_consecutive_hot_day():
    days = classify_daily_hazard(_days((35, 24), (36, 24), (35, 24), (34, 24), (35, 24)), hot_night_tmin_c=26.5)
    assert [d["level"] for d in days] == [2, 2, 3, 1, 2]
    assert [d["hot_day_run"] for d in days] == [1, 2, 3, 0, 1]


def test_heatwave_counts_observed_days_before_forecast():
    days = classify_daily_hazard(_days((35, 24)), hot_night_tmin_c=26.5, prior_hot_days=2)
    assert days[0]["hot_day_run"] == 3
    assert days[0]["level"] == 3


def test_escalation_caps_at_level_four():
    days = classify_daily_hazard(_days((41, 30)), hot_night_tmin_c=26.5, prior_hot_days=5)
    assert days[0]["level"] == 4


@pytest.mark.parametrize(
    ("hazard", "static", "expected"),
    [
        (None, 4, None), (0, 4, 0), (0, None, 0),
        (1, 0, 1), (1, 2, 1), (1, 3, 2),
        (2, 1, 1), (2, 2, 2), (2, 4, 3),
        (3, 0, 2), (3, 3, 4),
        (4, 0, 3), (4, 4, 4), (4, None, 4),
        (2.0, 0.0, 1), (0.0, 2.0, 0),
    ],
)
def test_daily_matrix(hazard, static, expected):
    assert combine_daily_level(hazard, static) == expected


@pytest.mark.parametrize("changed", [False, True])
def test_workbench_supplies_the_same_levels_as_village_ranking(authenticated_client, monkeypatch, changed):
    def rule(hazard, static):
        if changed and (hazard, static) == (2, 1):
            return 4
        return combine_daily_level(hazard, static)

    # 用临时规则确认模板读取当前服务，避免另存一张数值恰巧相同的表。
    monkeypatch.setattr("services.heat_risk_workbench_service.combine_daily_level", rule)
    response = authenticated_client.get("/heat-exposure-gis?ui=workbench")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    marker = "data-daily-levels='"
    assert html.count(marker) == 1
    matrix = json.loads(html.split(marker)[1].split("'", 1)[0])
    assert matrix == [
        [rule(hazard, static) for static in range(5)]
        for hazard in range(5)
    ]


def test_rank_villages_orders_by_daily_then_static():
    villages = [
        {"name": "甲", "static_level": 1, "static_score": 30, "population": 100, "elderly_ratio": 0.5},
        {"name": "乙", "static_level": 3, "static_score": 65, "population": 50, "elderly_ratio": 0.4},
        {"name": "丙", "static_level": 3, "static_score": 65, "population": 200, "elderly_ratio": 0.4},
    ]
    ranked = rank_villages(villages, {"level": 2, "reasons": []}, limit=0)
    assert [v["name"] for v in ranked] == ["丙", "乙", "甲"]
    assert [v["daily_level"] for v in ranked] == [3, 3, 1]
    assert ranked[0]["elderly_estimate"] == 80


@pytest.mark.parametrize("invalid", [False, True, "2", 1.5, -1, 5, float("nan"), float("inf"), [], {}])
def test_invalid_levels_do_not_rank_or_interrupt_valid_villages(invalid):
    valid = {"name": "有效零级点", "static_level": 0.0, "static_score": 0}
    bad = {"name": "坏等级点", "static_level": invalid, "static_score": 99}
    ranked = rank_villages([bad, valid], {"level": 2.0})
    assert [(row["name"], row["daily_level"]) for row in ranked] == [("有效零级点", 1)]
    assert rank_villages([valid], {"level": invalid}) == []
    assert combine_daily_level(invalid, 2) is None
    assert combine_daily_level(0, invalid) is None
    assert combine_daily_level(2, invalid) is None


@pytest.mark.parametrize("unknown", [None, False, True, "2", "bad", float("nan"), float("inf"), {}])
def test_ranking_keeps_verified_level_and_omits_unusable_measurements(unknown):
    missing = {"name": "A", "static_level": 2, "static_score": unknown, "hotspot": unknown,
               "facility_km": unknown, "population": 100, "elderly_ratio": unknown}
    zero = {"name": "Z", "static_level": 2, "static_score": 0, "hotspot": 0,
            "facility_km": 0, "population": 100, "elderly_ratio": 0}
    incomplete, known = rank_villages([missing, zero], {"level": 2})
    assert [incomplete["name"], known["name"]] == ["A", "Z"]
    assert known["daily_level"] == incomplete["daily_level"] == 2
    assert known["elderly_estimate"] == 0 and known["static_score"] == 0
    assert incomplete["elderly_estimate"] is None and incomplete["reasons"] == []
    assert all(incomplete[key] is None for key in ("static_score", "hotspot", "facility_km", "elderly_ratio"))


def test_zero_population_is_recorded_without_an_elderly_estimate():
    village = {"name": "未估算", "static_level": 1, "population": 0, "elderly_ratio": 0.5}
    result, = rank_villages([village], {"level": 0})
    assert result["population"] == 0
    assert result["elderly_estimate"] is None
    assert result["reasons"] == []


# ---------------------------------------------------------------------------
# 坐标换算
# ---------------------------------------------------------------------------

_DUCHANG_POINTS = ((116.2, 29.33), (116.55, 29.2), (116.05, 29.6))


def test_gcj_round_trip_is_sub_meter():
    for lon, lat in _DUCHANG_POINTS:
        g_lon, g_lat = wgs84_to_gcj02(lon, lat)
        offset_m = haversine_km(lon, lat, g_lon, g_lat) * 1000
        assert 100 < offset_m < 800
        w_lon, w_lat = gcj02_to_wgs84(g_lon, g_lat)
        assert haversine_km(lon, lat, w_lon, w_lat) * 1000 < 0.5


def test_js_coordinate_conversions_and_distances_match_python():
    node = shutil.which("node")
    if not node:
        pytest.skip("前端行为回归需要 Node.js")

    cases = []
    for wgs in _DUCHANG_POINTS:
        gcj = wgs84_to_gcj02(*wgs)
        cases.append(("wgsToGcj", wgs, gcj))
        cases.append(("gcjToWgs", gcj, gcj02_to_wgs84(*gcj)))
    # 县内距离、重合点、跨日期变更线和对跖点分别覆盖不同的角距边界。
    for coords in ((*_DUCHANG_POINTS[0], *_DUCHANG_POINTS[1]), (0, 0, 0, 0),
                   (179.9, 0, -179.9, 0), (0, 0, 180, 0)):
        cases.append(("haversineKm", coords, haversine_km(*coords)))

    runner = """
        const fs = require('node:fs');
        const window = {};
        const file = process.argv[1];
        require('node:vm').runInNewContext(fs.readFileSync(file, 'utf8'), {window}, {filename: file});
        const calls = JSON.parse(fs.readFileSync(0, 'utf8'));
        console.log(JSON.stringify(calls.map(([name, args]) => window.heatGridGeometry[name](...args))));
    """
    result = subprocess.run(
        [node, "-e", runner, str(PROJECT_ROOT / "static/js/heat-grid-geometry.js")],
        input=json.dumps([(name, args) for name, args, _ in cases]),
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
    for (name, args, expected), actual in zip(cases, json.loads(result.stdout), strict=True):
        assert actual == pytest.approx(expected, abs=1e-9, rel=0), (name, args)


# ---------------------------------------------------------------------------
# 风险分数据
# ---------------------------------------------------------------------------

def test_workbench_cells_align_with_published_geojson():
    workbench = _workbench()
    geojson = json.loads(CELLS_PATH.read_text(encoding="utf-8"))
    cell_ids = [f["properties"]["cell_id"] for f in geojson["features"] if f["properties"]["feature_type"] == "modis_cell"]
    assert workbench["cells"]["cell_id"] == cell_ids
    assert all(len(values) == len(cell_ids) for values in workbench["cells"].values())


def test_workbench_counts_and_masks():
    workbench = _workbench()
    meta, cells = workbench["metadata"], workbench["cells"]
    counts = meta["counts"]

    assert meta["schema_version"] == "2.0.0"
    assert counts["cells"] == 2593
    assert counts["water_masked_cells"] == 626
    assert counts["land_cells"] == 1967
    assert counts["scored_cells"] == sum(cells["scored"]) == 1606
    assert sum(counts["level_counts"]) == counts["scored_cells"]
    for i in range(counts["cells"]):
        if cells["scored"][i]:
            assert cells["land"][i] == 1
            assert 0 <= cells["score"][i] <= 100
        else:
            assert cells["score"][i] is None and cells["level"][i] is None


def test_score_is_geometric_mean_of_components():
    cells = _workbench()["cells"]
    checked = 0
    for i, scored in enumerate(cells["scored"]):
        if not scored:
            continue
        expected = 100 * (cells["hazard_pct"][i] / 100 * cells["exposure_pct"][i] / 100 * cells["vulnerability_pct"][i] / 100) ** (1 / 3)
        # 分量按 0.01 个百分点发布，重算误差应小于 0.2 分。
        assert math.isclose(cells["score"][i], expected, abs_tol=0.2)
        level = sum(cells["score"][i] >= b for b in (20, 40, 60, 80))
        assert cells["level"][i] == level
        checked += 1
    assert checked == 1606


def test_stability_interval_brackets_rank():
    cells = _workbench()["cells"]
    for i, scored in enumerate(cells["scored"]):
        if scored:
            assert cells["top_pct_p05"][i] <= cells["top_pct_p95"][i]
            assert 0 < cells["top_pct"][i] <= 100


def test_hotspots_have_significant_z():
    workbench = _workbench()
    cells = workbench["cells"]
    hot = [cells["gi_z"][i] for i, b in enumerate(cells["gi_bin"]) if b > 0]
    cold = [cells["gi_z"][i] for i, b in enumerate(cells["gi_bin"]) if b < 0]
    assert len(hot) == workbench["metadata"]["counts"]["hotspot_cells"] > 0
    assert min(hot) > 1.96
    assert max(cold) < -1.96


def test_townships_and_facilities_cover_county():
    workbench = _workbench()
    townships = workbench["townships"]["features"]
    assert len(townships) == 24
    assert {t["properties"]["name_zh"] for t in townships} >= {"都昌镇", "北山乡", "周溪镇", "蔡岭镇"}
    assert sum(t["properties"]["cells"] for t in townships) == 2593
    facilities = workbench["facilities"]
    assert len(facilities) == 24
    assert any(f["precision"] == "exact" for f in facilities)
    assert all(116.0 < f["lon"] < 116.7 and 29.0 < f["lat"] < 29.7 for f in facilities)


def test_daily_threshold_comes_from_local_climate():
    daily = _workbench()["metadata"]["daily"]
    assert daily["hot_night_tmin_c"] == 26.5
    assert daily["climate_sample"]["days"] == 1036


def test_committed_workbench_matches_builder(tmp_path):
    rebuilt = build_workbench_data(CELLS_PATH, TOWNSHIPS_PATH, CLIMATE_PATH, tmp_path / "wb.json")
    committed = _workbench()
    assert rebuilt["cells"] == committed["cells"]
    assert rebuilt["facilities"] == committed["facilities"]
    assert rebuilt["townships"] == committed["townships"]
    for key in ("counts", "score_method", "bivariate", "hotspot", "stability", "daily", "input_fingerprints"):
        assert rebuilt["metadata"][key] == committed["metadata"][key]


def test_village_points_convert_site_coordinates(app):
    from services.heat_risk_workbench_service import village_points

    with app.app_context():
        villages = village_points(app.config["COMMUNITY_COORDS_GCJ"])
    assert len(villages) == 16
    by_name = {v["name"]: v for v in villages}
    assert by_name["岭背徐村"]["township"] == "北山乡"
    assert by_name["庙北吴村"]["township"] == "都昌镇"
    gcj = app.config["COMMUNITY_COORDS_GCJ"]["岭背徐村"]
    shift_m = haversine_km(gcj[0], gcj[1], by_name["岭背徐村"]["lon_wgs84"], by_name["岭背徐村"]["lat_wgs84"]) * 1000
    assert 300 < shift_m < 700


def test_transparency_lists_new_metrics(client):
    body = client.get("/transparency").get_data(as_text=True)
    for anchor in ("gis-risk-score", "gis-daily-level", "gis-hotspot", "gis-rank-stability"):
        assert f'id="{anchor}"' in body


def test_map_labels_escape_admin_entered_text():
    script = (PROJECT_ROOT / "static/js/heat-risk-workbench.js").read_text(encoding="utf-8")
    assert "function esc(value)" in script
    assert "esc(point.name)" in script
    assert "esc(entry.point.name)" in script
    assert "esc(referenceName(point))" in script
    assert "${point.name}<" not in script
    assert "${village.name}<" not in script


def test_tied_scores_share_rank():
    # 并列分值必须得到相同的“前 x%”，排名不能依赖排序算法对并列值的处理顺序。
    cells = _workbench()["cells"]
    by_score = {}
    for i, scored in enumerate(cells["scored"]):
        if scored:
            by_score.setdefault(cells["score"][i], set()).add(cells["top_pct"][i])
    assert any(len(v) == 1 for v in by_score.values())
    assert all(len(v) == 1 for v in by_score.values())

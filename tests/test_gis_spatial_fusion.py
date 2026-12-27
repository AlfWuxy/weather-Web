# -*- coding: utf-8 -*-
"""都昌网格两图、辅助试算、证据完整性与隐私边界。"""

import hashlib
import json
import re
from collections import Counter
from statistics import linear_regression, mean
from copy import deepcopy
from pathlib import Path

import pytest
from scipy.stats import spearmanr

from core.db_models import User
from core.status_content import FORBIDDEN_TERMS
from services.community_vulnerability_evidence import build_exploratory_rankings
from services.heat_exposure_gis_service import (
    APPROVED_BASE,
    APPROVED_FUSION,
    APPROVED_ROUTES,
    DEFAULT_GEOJSON_PATH,
    DEFAULT_PUBLIC_FACILITIES_PATH,
    DEFAULT_SPATIAL_FUSION_PATH,
    SpatialEvidenceError,
    build_enriched_public_geojson,
    load_public_facilities,
    load_spatial_fusion_bundle,
    load_spatial_fusion_evidence,
    merge_spatial_fusion_into_geojson,
)


def _canonical_sha256(payload):
    """按规范化 JSON 独立计算 payload_sha256。"""
    body = {k: v for k, v in payload.items() if k != "integrity"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _login_account(client, db_session, *, role="user", username="spatial_tester"):
    """创建账户并登录，返回 CSRF token。"""
    account = User(username=username, role=role)
    account.set_password("StrongTestPass123!")
    db_session.add(account)
    db_session.commit()

    csrf_token = "test-csrf-token"
    with client.session_transaction() as sess:
        sess["_csrf_token"] = csrf_token
    client.post(
        "/login",
        data={
            "username": username,
            "password": "StrongTestPass123!",
            "csrf_token": csrf_token,
        },
        follow_redirects=True,
    )
    return csrf_token


def test_dual_axis_rate_vs_burden_divergence():
    """核对可比范围、两张图的县级名次及刚好位于水面上的旧版第一格。"""
    bundle = load_spatial_fusion_bundle()
    audit = bundle["audit_summary"]
    summary = audit["dual_axis_summary"]
    cells = bundle["cells_by_id"]
    assert len(cells) == 2593
    assert Counter(r["comparison_status"] for r in cells.values()) == {
        "eligible": 1606, "water_review": 115, "no_population": 872,
    }
    assert audit["pop_count_is_proxy"] is True
    assert audit["methodology"]["weights"] == {
        "day": 0.2, "night": 0.2, "tree": 0.1, "built": 0.1, "population": 0.4,
    }
    assert summary["scored"] == 1606
    eligible = []
    for row in cells.values():
        if not row["positive_population_support"]:
            assert row["comparison_status"] == "no_population"
        elif row["permanent_water_pct"] >= 50:
            assert row["comparison_status"] == "water_review"
        else:
            assert row["comparison_status"] == "eligible"
            eligible.append(row)
            continue
        for key in (
            "hvi_intensity_score", "risk_burden_score", "hvi_intensity_rank_county",
            "risk_burden_rank_county", "population_density_proxy", "amount01", "night_lst_c",
            "reachable", "nearest_facility_drive_min", "e2sfca_score", "lst_water_adjusted_c",
        ):
            assert row.get(key) is None
    old_first = cells["h28v06-r0099-c0198"]
    assert old_first["age65_share_pct"] == 25.4188
    assert old_first["permanent_water_pct"] == 99.6012
    assert old_first["comparison_status"] == "water_review"
    assert old_first["hvi_intensity_score"] is None

    ordered = []
    for axis in ("hvi_intensity", "risk_burden"):
        rows = sorted(eligible, key=lambda r: (-r[axis + "_score"], r["cell_id"]))
        assert [r[axis + "_rank_county"] for r in rows] == list(range(1, 1607))
        assert summary["top10_" + axis + "_cells"] == [
            {"cell_id": r["cell_id"], "score": round(r[axis + "_score"], 4)}
            for r in rows[:10]
        ]
        ordered.append([r["cell_id"] for r in rows])
    overlap = {str(k): len(set(ordered[0][:k]) & set(ordered[1][:k])) for k in (50, 100, 200)}
    assert summary["overlap"] == overlap == {"50": 1, "100": 17, "200": 73}
    rho = spearmanr([r["hvi_intensity_score"] for r in eligible], [r["risk_burden_score"] for r in eligible])
    assert round(float(rho.statistic), 6) == summary["dual_axis_spearman_rho"] == 0.624124

    result = build_exploratory_rankings(bundle["villages_by_name"])
    assert result["metadata"]["unique_cell_count"] == 8
    assert len(result["rankings"]) == 16
    by_name = {item["community"]: item for item in result["rankings"]}
    assert by_name["庙北吴村"]["hvi_intensity_rank"] == by_name["庙北吴村"]["risk_burden_rank"] == 1
    assert by_name["庙北吴村"]["dual_axis_profile"] == "两图排名相同"
    assert by_name["伍家湾村"]["hvi_intensity_rank"] == 7
    assert by_name["伍家湾村"]["risk_burden_rank"] == 6
    assert by_name["伍家湾村"]["dual_axis_rank_gap"] == 1
    assert by_name["伍家湾村"]["dual_axis_profile"] == "估计量图排名靠前"
    for village in by_name.values():
        assert village["pop_count_is_proxy"] is True
        for axis in ("hvi_intensity", "risk_burden"):
            assert village[axis + "_score"] == cells[village["cell_id"]][axis + "_score"]
            assert village[axis + "_rank"] == village[axis + "_rank_within_16"]


def test_poyang_water_pixel_lst_adjustment():
    """用独立回归核对水面温差辅助试算。不能以拟合自身缩小温差来声称有效。"""
    bundle = load_spatial_fusion_bundle()
    audit = bundle["audit_summary"]["water_lst_correction"]
    rows = [r for r in bundle["cells_by_id"].values() if r["comparison_status"] == "eligible"]
    assert audit["used_for_primary"] is False
    assert audit["fit_sample_size"] == len(rows) == 1606
    fit = linear_regression([r["permanent_water_pct"] for r in rows], [r["q3_lst_c_mean"] for r in rows])
    assert round(fit.slope, 6) == audit["slope_c_per_water_pct"]
    assert round(fit.intercept, 6) == audit["intercept_c"]
    shore = [r for r in rows if 20 <= r["permanent_water_pct"] < 50]
    assert len(shore) == audit["shoreline_cell_count"] == 176
    assert all(r["poyang_shoreline_flag"] is True for r in shore)
    assert round(mean(r["q3_lst_c_mean"] for r in shore), 4) == audit["shoreline_raw_lst_mean_c"]
    for row in rows:
        trial = row["q3_lst_c_mean"] - audit["slope_c_per_water_pct"] * row["permanent_water_pct"]
        assert row["lst_water_adjusted_c"] == round(trial, 4)


def test_e2sfca_network_accessibility_and_public_facilities_only():
    """格心供需模拟与两图分开。未连接的四格仍可独立计算热环境分。"""
    facilities_payload = load_public_facilities()
    assert facilities_payload["verified_facility_count"] == facilities_payload["facility_count"] == 7
    assert "零个人住宅点位" in facilities_payload["notice"]
    for fac in facilities_payload["facilities"]:
        assert fac["coordinate_verified"] is True
        assert "公开公共设施" in fac["public_facility_notice"]
        assert not any(bad in fac for bad in ("phone", "mobile", "id_card", "home_address", "patient_name"))
    bundle = load_spatial_fusion_bundle()
    net = bundle["audit_summary"]["network_accessibility_summary"]
    assert net["reference_only"] is True and net["graph_directed"] is True
    assert net["positive_population_cells_total"] == 1721
    assert net["positive_population_cells_reachable"] == 1602
    assert net["positive_population_cells_disconnected"] == 4
    assert net["water_review_pct"] == 50
    cells = list(bundle["cells_by_id"].values())
    disconnected = [r for r in cells if r.get("reachable") is False]
    assert len(disconnected) == 4
    for cell in disconnected:
        assert cell["access_mode"] == "proxy_disconnected"
        assert cell["nearest_facility_drive_min"] is None
        assert cell["e2sfca_score"] is None and cell["hvi_intensity_score"] is not None
    reachable = [r for r in cells if r.get("reachable") is True]
    assert len(reachable) == 1602
    for cell in reachable:
        assert cell["permanent_water_pct"] < 50
        assert cell["detour_ratio"] >= 1.0
        assert cell["nearest_facility_drive_min"] >= 0.0
        assert 0.0 <= cell["e2sfca_score"] <= 100.0
        for mode in ("drive", "ebike", "walk"):
            assert cell["fastest_by_mode"][mode]["minutes"] <= cell["nearest_facility_" + mode + "_min"]

    enriched = build_enriched_public_geojson()
    fac_features = [
        feat for feat in enriched["features"]
        if (feat.get("properties") or {}).get("feature_type") == "public_facility"
    ]
    assert len(fac_features) == facilities_payload["verified_facility_count"]


def test_leave_one_out_rank_stability():
    """全量重算十种删除情景，并核对前百名单，不给秩相关系数人为定及格线。"""
    bundle = load_spatial_fusion_bundle()
    loo = bundle["audit_summary"]["leave_one_out_rank_stability"]
    rows = [r for r in bundle["cells_by_id"].values() if r["comparison_status"] == "eligible"]
    assert loo["evaluated_cell_count"] == len(rows) == 1606
    omissions = {r["omitted_indicator"]: r for r in loo["by_omitted_indicator"]}
    assert set(omissions) == {"day", "night", "built", "tree", "population"}

    def unit(value):
        return max(0.0, min(1.0, value))

    def order(values):
        indices = sorted(range(len(rows)), key=lambda i: (-round(values[i], 8), rows[i]["cell_id"]))
        return set(indices[:100])

    for axis in ("hvi_intensity", "risk_burden"):
        components = []
        for r in rows:
            pop = unit((r["age65_share_pct"] - 5) / 21) if axis == "hvi_intensity" else r["amount01"]
            components.append({
                "day": 20 * unit((r["q3_lst_c_mean"] - 29) / 10),
                "night": 20 * unit((r["night_lst_c"] - 23) / 4),
                "built": 10 * unit(r["built_up_pct"] / 50),
                "tree": 10 * (1 - r["tree_cover_pct"] / 100),
                "population": 40 * pop,
            })
        full = [sum(v.values()) for v in components]
        assert [r[axis + "_score"] for r in rows] == pytest.approx(full, rel=0, abs=1e-8)
        rs = []
        for omitted, record in omissions.items():
            partial = [sum(v for key, v in row.items() if key != omitted) for row in components]
            # 剩余权重整体乘同一正常数，不影响名次。
            rho = round(float(spearmanr(full, partial).statistic), 6)
            assert rho == record[axis + "_spearman_rho"]
            assert len(order(full) & order(partial)) == record[axis + "_retained100"]
            rs.append(rho)
        assert min(rs) == loo["min_" + axis + "_spearman_rho"]
        assert round(mean(rs), 6) == loo["mean_" + axis + "_spearman_rho"]
    assert omissions["population"]["hvi_intensity_retained100"] == 23
    assert omissions["night"]["risk_burden_retained100"] == 67


def test_spatial_evidence_fail_closed_on_missing_or_tampered_bundle(
    tmp_path,
    app,
    client,
    db_session,
):
    """验证公开设施或空间融合证据包缺失、SHA-256 篡改或含 PII 时严格 fail-closed。"""
    missing_fac = tmp_path / "missing_facilities.json"
    missing_fusion = tmp_path / "missing_fusion.json"

    with pytest.raises(SpatialEvidenceError) as exc_missing_fac:
        load_public_facilities(missing_fac)
    assert exc_missing_fac.value.code == "evidence_unreadable"

    with pytest.raises(SpatialEvidenceError) as exc_missing_fusion:
        load_spatial_fusion_evidence(missing_fusion, facilities_path=DEFAULT_PUBLIC_FACILITIES_PATH)
    assert exc_missing_fusion.value.code == "evidence_unreadable"

    # 篡改公开设施点位后未更新 integrity.payload_sha256 -> 严格拒绝
    fac_data = json.loads(Path(DEFAULT_PUBLIC_FACILITIES_PATH).read_text(encoding="utf-8"))
    tampered_fac = deepcopy(fac_data)
    tampered_fac["facilities"][0]["name"] = "被篡改设施"
    tampered_fac_path = tmp_path / "tampered_facilities.json"
    tampered_fac_path.write_text(json.dumps(tampered_fac, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(SpatialEvidenceError) as exc_fac:
        load_public_facilities(tampered_fac_path)
    assert exc_fac.value.code == "integrity_sha256_mismatch"

    # 篡改空间融合网格指标后未更新 integrity.payload_sha256 -> 严格拒绝
    fusion_data = json.loads(Path(DEFAULT_SPATIAL_FUSION_PATH).read_text(encoding="utf-8"))
    tampered_fusion = deepcopy(fusion_data)
    tampered_fusion["cells"][0]["hvi_intensity_score"] = 99.9999
    tampered_fusion_path = tmp_path / "tampered_fusion.json"
    tampered_fusion_path.write_text(json.dumps(tampered_fusion, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(SpatialEvidenceError) as exc_fusion:
        load_spatial_fusion_evidence(
            tampered_fusion_path,
            facilities_path=DEFAULT_PUBLIC_FACILITIES_PATH,
        )
    assert exc_fusion.value.code == "integrity_sha256_mismatch"
    # 仅重算包内指纹不能令未经复核的新权重或异常值获准。
    tampered_fusion["integrity"]["payload_sha256"] = _canonical_sha256(tampered_fusion)
    regenerated = tmp_path / "rehashed.json"
    regenerated.write_text(json.dumps(tampered_fusion, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SpatialEvidenceError) as unverified:
        load_spatial_fusion_evidence(regenerated)
    assert unverified.value.code == "spatial_revision_unverified"
    assert build_exploratory_rankings(
        ["吴家仓"], spatial_fusion_path=regenerated,
    )["status"] == "unavailable"
    tampered_fusion["cells"][0]["patient_name"] = "虚构测试值"
    tampered_fusion["integrity"]["payload_sha256"] = _canonical_sha256(tampered_fusion)
    regenerated.write_text(json.dumps(tampered_fusion, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SpatialEvidenceError) as pii:
        load_spatial_fusion_evidence(regenerated)
    assert pii.value.code == "forbidden_pii_field"

    with pytest.raises(SpatialEvidenceError):
        build_enriched_public_geojson(
            geojson_path=DEFAULT_GEOJSON_PATH,
            spatial_fusion_path=tampered_fusion_path,
            public_facilities_path=DEFAULT_PUBLIC_FACILITIES_PATH,
        )

    bad_rank = build_exploratory_rankings(
        ["庙北吴村"],
        geojson_path=DEFAULT_GEOJSON_PATH,
        spatial_fusion_path=tampered_fusion_path,
        public_facilities_path=DEFAULT_PUBLIC_FACILITIES_PATH,
    )
    assert bad_rank["status"] == "unavailable"
    assert bad_rank["rankings"] == []
    assert bad_rank["metadata"]["eligible_community_count"] == 0

    # 注入敏感个人字段并重算合法 SHA-256 -> 公开导出字段安全检查仍 fail-closed
    pii_fac = deepcopy(fac_data)
    pii_fac["facilities"][0]["home_address"] = "某村1号私宅"
    pii_fac["integrity"]["payload_sha256"] = _canonical_sha256(pii_fac)
    pii_fac_path = tmp_path / "pii_facilities.json"
    pii_fac_path.write_text(json.dumps(pii_fac, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SpatialEvidenceError) as exc_pii:
        load_public_facilities(pii_fac_path)
    assert exc_pii.value.code == "forbidden_pii_field"

    # 测试 /heat-exposure-gis 页面在空间融合证据包篡改时严格进入降级提示而非代填演示数据
    gis_dir = tmp_path / "data" / "gis"
    gis_dir.mkdir(parents=True, exist_ok=True)
    (gis_dir / "duchang_heat_exposure_cells.geojson").write_bytes(
        Path(DEFAULT_GEOJSON_PATH).read_bytes()
    )
    (gis_dir / "duchang_public_facilities.json").write_bytes(
        Path(DEFAULT_PUBLIC_FACILITIES_PATH).read_bytes()
    )
    (gis_dir / "duchang_spatial_fusion_evidence.json").write_text(
        json.dumps(tampered_fusion, ensure_ascii=False),
        encoding="utf-8",
    )
    _login_account(client, db_session)
    old_static_folder = app.static_folder
    try:
        app.static_folder = str(tmp_path)
        resp = client.get("/heat-exposure-gis")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "证据包完整性校验未通过或文件缺失" in html
        assert "绝不使用演示数据替代" in html
        assert 'id="gisToggleFacilities"' not in html
        assert 'id="spatialFusionAuditTitle"' not in html
        assert _comparison_config(html) == {"base": APPROVED_BASE}
    finally:
        app.static_folder = old_static_folder


@pytest.mark.parametrize("content", [None, b"{}", b"not a geojson file"])
def test_base_failure_withholds_display_and_download(app, authenticated_client, tmp_path, monkeypatch, content):
    """模拟底图缺失或版本不符，确保统计、下载、脚本与通过标识均不下发。"""
    target = tmp_path / "data/gis" / DEFAULT_GEOJSON_PATH.name
    target.parent.mkdir(parents=True)
    if content is not None:
        target.write_bytes(content)
    monkeypatch.setattr(app, "static_folder", str(tmp_path))
    response = authenticated_client.get("/heat-exposure-gis")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'id="gisBaseUnavailable"' in html and "基础图层暂不可用" in html
    # 全站共享的说明字典始终保留方法文档。这里只核对此页下发的地图入口和结果。
    html = re.sub(r'<script[^>]+id="metricExplanationCatalog"[^>]*>.*?</script>', "", html, flags=re.S)
    for field in (
        "独立复核程序通过", "可查看已核验", "2,593", "250,270", "dcConfig",
        "gisToggleFacilities", "gisStatLine", "gisDownload", "data-geojson-url", "gisLayerButtons",
        DEFAULT_GEOJSON_PATH.name, "js/heat-exposure-gis.js", "js/duchang-map-ui.js",
    ):
        assert field not in html


def _comparison_config(html):
    match = re.search(r'<script[^>]+id="dcConfig"[^>]*>(.*?)</script>', html, re.DOTALL)
    assert match is not None
    return json.loads(match.group(1))


def test_public_outputs_zero_pii_zero_forbidden_terms_and_boundary_notice(
    client,
    db_session,
):
    """验证公开 GeoJSON、GIS 地图页、社区风险页与 v2 API 无 PII、无禁用词且带边界声明。"""
    geojson_payload = build_enriched_public_geojson()
    geojson_text = json.dumps(geojson_payload, ensure_ascii=False)
    cell_features = [
        f for f in geojson_payload["features"]
        if (f.get("properties") or {}).get("feature_type") == "modis_cell"
    ]
    assert len(cell_features) == 2593
    assert "hvi_intensity_score" in cell_features[0]["properties"]
    assert "risk_burden_score" in cell_features[0]["properties"]
    assert "lst_water_adjusted_c" in cell_features[0]["properties"]
    assert "e2sfca_score" in cell_features[0]["properties"]
    assert "detour_ratio" in cell_features[0]["properties"]

    # 直接核对 merge_spatial_fusion_into_geojson 向后兼容扩展性
    base_geo = json.loads(Path(DEFAULT_GEOJSON_PATH).read_text(encoding="utf-8"))
    merged = merge_spatial_fusion_into_geojson(base_geo)
    assert len(merged["features"]) == len(base_geo["features"]) + 7

    csrf_token = _login_account(client, db_session, role="user", username="spatial_public_view")

    gis_resp = client.get("/heat-exposure-gis")
    assert gis_resp.status_code == 200
    gis_html = gis_resp.get_data(as_text=True)
    assert "水面温差试算" in gis_html
    assert "留一法" in gis_html
    assert "模型" in gis_html
    assert "同一家卫生院" in gis_html
    assert "OpenStreetMap" in gis_html
    assert "GeoNames" in gis_html
    config = _comparison_config(gis_html)
    assert config["base"] == APPROVED_BASE
    assert config["routes"]["hash"] == APPROVED_ROUTES
    assert config["fusion"]["hash"] == hashlib.sha256(DEFAULT_SPATIAL_FUSION_PATH.read_bytes()).hexdigest()
    assert len(config["markers"]) == 7
    points = load_public_facilities()["facilities"]
    assert config["markers"] == [
        {field: point[field] for field in ("lon", "lat", "name", "cell_id")} for point in points
    ]
    assert "1 个卫生院位置和 6 个公共代表点" in gis_html
    assert "道路往返另核 19 个卫生院参考点" in gis_html
    assert 'id="gisBaseVerified" hidden' in gis_html and 'id="gisToggleFacilities" disabled' in gis_html
    assert 'id="gisDownload" download="duchang_heat_exposure_cells.geojson" hidden' in gis_html
    assert not re.search(r'<a\b[^>]*href="[^"]*duchang_heat_exposure_cells\.geojson', gis_html)

    risk_resp = client.get("/community-risk")
    assert risk_resp.status_code == 200
    risk_html = risk_resp.get_data(as_text=True)
    assert "约 1 km 网格只供历史筛查，不能判断个人健康或实际路程" in risk_html
    assert "公共参考点，只核对了位置，不代表服务能力。" in risk_html
    assert "65岁及以上占比图" in risk_html
    assert "65岁及以上估计量图" in risk_html

    api_resp = client.post(
        "/api/community/risk-map-v2",
        json={"location": "都昌", "csrf_token": csrf_token, "weather": {}},
    )
    assert api_resp.status_code == 200
    api_payload = api_resp.get_json()
    assert api_payload["ranking_mode"] == "exploratory_geospatial_screening"
    assert (
        api_payload["ranking_metadata"]["boundary_disclaimer"]
        == "约 1 km 网格只供历史筛查，不能判断个人健康或实际路程"
    )
    assert len(api_payload["map_data"]["public_facilities"]) == 7
    assert all(
        "公共参考点，只核对了位置，不代表服务能力。" in fac.get("public_facility_notice", "")
        for fac in api_payload["map_data"]["public_facilities"]
    )
    api_text = json.dumps(api_payload, ensure_ascii=False)
    scales = api_payload["ranking_metadata"]["spatial_fusion"]["layer_scales"]
    for field in ("hvi_intensity_score", "risk_burden_score", "e2sfca_score", "lst_water_adjusted_c"):
        assert scales[field]["breaks"] == config["layers"][field]["breaks"]
        assert scales[field]["palette"] == config["layers"][field]["palette"]
    assert len(api_payload["map_data"]["features"]) == 16
    for feature in api_payload["map_data"]["features"]:
        props = feature["properties"]
        expected = next(f["properties"] for f in cell_features if f["properties"]["cell_id"] == props["cell_id"])
        for key in ("hvi_intensity_score", "risk_burden_score", "night_lst_c", "share01",
                    "amount01", "heat01", "surface01", "comparison_status"):
            assert props[key] == expected[key]

    phone_re = re.compile(r"(?<![\d.])1[3-9]\d{9}(?!\d)")
    pii_keys = ('"phone"', '"mobile"', '"id_card"', '"patient_name"', '"home_address"')
    for label, text in (
        ("geojson", geojson_text),
        ("model_inputs", DEFAULT_GEOJSON_PATH.with_name("duchang_aging_inputs.json").read_text(encoding="utf-8")),
        ("routes", DEFAULT_GEOJSON_PATH.with_name("duchang_route_evidence.json").read_text(encoding="utf-8")),
        ("fusion", DEFAULT_SPATIAL_FUSION_PATH.read_text(encoding="utf-8")),
        ("heat_exposure_gis_html", gis_html),
        ("community_risk_html", risk_html),
        ("community_risk_api_v2", api_text),
    ):
        lower_text = text.lower()
        for term in FORBIDDEN_TERMS:
            assert term.lower() not in lower_text, f"{label} 包含禁用词: {term}"
        for key in pii_keys:
            assert key not in lower_text, f"{label} 包含疑似个人字段: {key}"
        assert not phone_re.search(text), f"{label} 包含疑似手机号"
        assert ("/User" + "s/") not in text, f"{label} 泄露本机路径"


def test_fixed_input_fingerprints_and_binned_aging_scores():
    """四个固定版本相互核对。量档为零的网格仍可比较，不能当作缺值。"""
    fusion = load_spatial_fusion_evidence(geojson_path=DEFAULT_GEOJSON_PATH)
    raw = json.loads(DEFAULT_SPATIAL_FUSION_PATH.read_bytes())
    assert fusion["payload_sha256"] == APPROVED_FUSION == _canonical_sha256(raw)
    inputs_path = DEFAULT_GEOJSON_PATH.with_name("duchang_aging_inputs.json")
    inputs = json.loads(inputs_path.read_bytes())
    assert fusion["input_fingerprints"] == {
        "duchang_heat_exposure_cells_geojson_sha256": hashlib.sha256(DEFAULT_GEOJSON_PATH.read_bytes()).hexdigest(),
        "duchang_public_facilities_json_sha256": hashlib.sha256(DEFAULT_PUBLIC_FACILITIES_PATH.read_bytes()).hexdigest(),
        "duchang_aging_inputs_sha256": hashlib.sha256(inputs_path.read_bytes()).hexdigest(),
    }
    assert inputs["sources"]["grid"] == APPROVED_BASE
    eligible = {r["cell_id"]: r for r in fusion["cells"] if r["comparison_status"] == "eligible"}
    assert len(inputs["rows"]) == len(eligible) == 1606
    assert set(eligible) == {row[0] for row in inputs["rows"]}
    for data in inputs["rows"]:
        row = dict(zip(inputs["columns"], data, strict=True))
        cell = eligible[row["cell_id"]]
        assert row["night_lst_c"] == cell["night_lst_c"]
        assert row["paired_dates"] == cell["paired_dates"] <= min(cell["night_dates"], 460)
        assert cell["amount01"] == row["age65_amount_band"] / 20
        assert cell["risk_burden_score"] is not None
    assert sum(c["amount01"] == 0 for c in eligible.values()) == 14


def test_unavailable_road_layer_preserves_other_verified_inputs(app, client, db_session, tmp_path, monkeypatch):
    """独立路程层损坏时，只撤下该层，不借格心分钟数补位。"""
    gis_dir = tmp_path / "data" / "gis"
    gis_dir.mkdir(parents=True)
    for source in (DEFAULT_GEOJSON_PATH, DEFAULT_PUBLIC_FACILITIES_PATH, DEFAULT_SPATIAL_FUSION_PATH):
        (gis_dir / source.name).write_bytes(source.read_bytes())
    _login_account(client, db_session)
    monkeypatch.setattr(app, "static_folder", str(tmp_path))
    for corrupt in (False, True):
        if corrupt:
            (gis_dir / "duchang_route_evidence.json").write_text("{}", encoding="utf-8")
        response = client.get("/heat-exposure-gis")
        assert response.status_code == 200
        config = _comparison_config(response.get_data(as_text=True))
        assert "routes" not in config
        assert config["base"] == APPROVED_BASE
        assert "fusion" in config and len(config["markers"]) == 7


def test_rebuild_reversed_aging_input_keeps_rank_scores_and_audit():
    """同一份历史输入逆序，结果按网格编号核对。旧代理的独立有向图见步行专项测试。"""
    from scripts.gis import aging_grid

    grid = {
        f["id"]: f["properties"] for f in json.loads(DEFAULT_GEOJSON_PATH.read_bytes())["features"]
        if f["properties"]["feature_type"] == "modis_cell"
    }
    inputs = json.loads(aging_grid.INPUT.read_bytes())
    reference = aging_grid.derive(grid, inputs)
    inputs["rows"].reverse()
    assert aging_grid.derive(dict(reversed(grid.items())), inputs) == reference
    inputs["rows"][0] = inputs["rows"][1]
    with pytest.raises(ValueError, match="一一对应"):
        aging_grid.derive(grid, inputs)


def test_rebuild_fusion_from_frozen_inputs_in_memory():
    """从公开聚合输入复算整包，测试不写入项目数据。"""
    pytest.importorskip("networkx", reason="重建格心代理需要离线网络分析依赖")
    from scripts.build_duchang_spatial_accessibility import build_spatial_evidence

    built = build_spatial_evidence()
    assert _canonical_sha256(built) == APPROVED_FUSION
    assert built == json.loads(DEFAULT_SPATIAL_FUSION_PATH.read_bytes())


def test_standalone_facility_rejects_edited_explanations_even_with_fresh_local_digest(tmp_path):
    raw = json.loads(DEFAULT_PUBLIC_FACILITIES_PATH.read_bytes())
    assert raw["overpass_probe"]["scope"] == "historical_only"
    assert len(raw["facilities"]) == 7
    assert sum(f["facility_type"] == "township_central_health_center" for f in raw["facilities"]) == 1
    raw["limitations"] = []
    raw["integrity"]["payload_sha256"] = _canonical_sha256(raw)
    path = tmp_path / "unapproved.json"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SpatialEvidenceError) as exc:
        load_public_facilities(path)
    assert exc.value.code == "unapproved_facilities"


def test_per_cell_api_agrees_with_frozen_website_for_every_cell_and_both_ranks():
    """单格接口与网页发布文件交叉核对，不读旧排名作输入。"""
    from core.normalization import compute_dual_axis_spatial_scores

    raw = json.loads(DEFAULT_SPATIAL_FUSION_PATH.read_bytes())
    expected = {p["cell_id"]: p for p in raw["cells"]}
    age = json.loads(DEFAULT_GEOJSON_PATH.with_name("duchang_aging_inputs.json").read_bytes())
    lookup = {r[0]: dict(zip(age["columns"], r, strict=True)) for r in age["rows"]}
    properties = [dict(f["properties"], **lookup.get(f["id"], {}))
                  for f in json.loads(DEFAULT_GEOJSON_PATH.read_bytes())["features"]
                  if f["properties"]["feature_type"] == "modis_cell"]
    scored = compute_dual_axis_spatial_scores(properties[::-1])
    assert len(scored) == len(expected) == 2593
    assert Counter(p["comparison_status"] for p in scored) == {
        "eligible": 1606, "water_review": 115, "no_population": 872,
    }
    for p in scored:
        prior = expected[p["cell_id"]]
        for k in ("comparison_status", "hvi_intensity_score", "risk_burden_score"):
            assert p[k] == prior[k]
    for axis in ("hvi_intensity", "risk_burden"):
        ranked = sorted((p for p in scored if p["status"] == "ok"),
                        key=lambda x: (-x[axis + "_score"], x["cell_id"]))
        for rank, p in enumerate(ranked, 1):
            assert rank == expected[p["cell_id"]][axis + "_rank_county"]


def test_no_old_population_or_water_substitution_and_no_retained_rank():
    from core.normalization import compute_dual_axis_spatial_scores as score
    from core.normalization import leave_one_out_rank_stability as check

    x = dict(positive_population_support=True, q3_lst_c_mean=33., night_lst_c=24., permanent_water_pct=0.,
             age65_share_pct=25., age65_amount_band=0, tree_cover_pct=70., built_up_pct=2.,
             lst_water_adjusted_c=70., population_density_proxy=1., pop_total=1200,
             hvi_intensity_rank_county=1, risk_burden_rank_county=3)
    assert score(x)["status"] == "ok"
    for k, value in (("age65_amount_band", None), ("age65_amount_band", 1.5), ("age65_share_pct", -1),
                     ("night_lst_c", None), ("q3_lst_c_mean", None), ("tree_cover_pct", float("nan")),
                     ("positive_population_support", 1), ("permanent_water_pct", True), ("built_up_pct", 120),
                     ("age65_amount_band", False), ("permanent_water_pct", float("inf"))):
        row = score([dict(x, **{k: value})])[0]
        assert row["status"] == "unavailable" and row["comparison_status"] == "incomplete"
        assert row["risk_burden_score"] is row["hvi_intensity_score"] is None
        assert row["risk_burden_rank_county"] is row["hvi_intensity_rank_county"] is None
    assert check([x] * 3, ["q3_lst_c_mean", "missing"])["status"] == "unavailable"
    assert check(baseline_scores=[1, 2, 3], perturbed_scores_by_key={"day": [1, float("nan"), 2]})[
        "status"] == "unavailable"

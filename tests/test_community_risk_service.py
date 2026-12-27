# -*- coding: utf-8 -*-

import math

from core.time_utils import utcnow
from services.community_risk_service import CommunityRiskService


def _synthetic_current(temperature, **extras):
    """仅给离线测试提供来源与观测时间，不访问真实天气。"""
    return {
        "temperature": temperature, "data_source": "QWeather", "observed_at": utcnow().isoformat(),
        **extras,
    }


def _build_service_with_fixed_profile():
    service = CommunityRiskService()
    service.community_profiles = {
        "测试社区": {
            "id": 1,
            "name": "测试社区",
            "location": "测试地点",
            "latitude": 29.35,
            "longitude": 116.37,
            "population": 100,
            "elderly_ratio": 0.4,
            "chronic_disease_ratio": 0.15,
            "green_space_ratio": 0.1,
            "heat_island_index": 0.5,
            "medical_accessibility": 0.6,
            "baseline_visits": 5.0,
        }
    }
    return service


def test_excess_risk_normalization_avoids_hard_saturation():
    service = _build_service_with_fixed_profile()

    elevated = service.calculate_community_risk_score("测试社区", weather_rr=2.42)
    calm = service.calculate_community_risk_score("测试社区", weather_rr=1.0)

    assert 0 < elevated["normalized_score"] < 100
    assert calm["normalized_score"] == 0.0
    assert elevated["expected_excess_visits"] > 0

    formula = elevated["hazard_formula"]
    assert formula["expression"] == (
        "Excess=max(WeatherRR-1,0)×VI×BaselineVisits; "
        "Hazard=clip((1-exp(-Excess/Efold))×100,0,100)"
    )
    assert set(formula) == {
        "expression",
        "weather_rr",
        "vi",
        "baseline_visits",
        "excess",
        "efold",
        "hazard",
    }

    recomputed_excess = (
        max(formula["weather_rr"] - 1.0, 0.0)
        * formula["vi"]
        * formula["baseline_visits"]
    )
    recomputed_hazard = min(
        100.0,
        max(0.0, (1.0 - math.exp(-recomputed_excess / formula["efold"])) * 100.0),
    )
    assert math.isclose(formula["excess"], recomputed_excess, rel_tol=0, abs_tol=1e-12)
    assert math.isclose(formula["hazard"], recomputed_hazard, rel_tol=0, abs_tol=1e-12)
    assert elevated["normalized_score"] == round(formula["hazard"], 1)


def test_no_registry_never_invents_villages_or_baseline_visits():
    """离线无资料不自动产生示范村、人口、地点、预测分或患者基线。"""
    service = CommunityRiskService()
    assert service.community_profiles == {}
    assert service.community_profile_status["code"] == "no_registry"
    assert not service.community_profile_status["available"]
    assert service.public_coordinates() == {}
    assert service.get_all_communities() == []
    assert service.map_directory(include_residents=True) == []
    assert service.get_community_profile("合成社区") is None


def test_empty_community_table_uses_canonical_exploratory_screening(
    app,
    db_session,
    monkeypatch,
):
    class FailingDLNM:
        def calculate_rr(self, *_args, **_kwargs):
            raise RuntimeError("simulated DLNM failure")

    monkeypatch.setattr(
        "services.dlnm_risk_service.get_dlnm_service",
        lambda: FailingDLNM(),
    )
    service = CommunityRiskService()

    assert service.community_profiles == {}
    assert service.community_profile_status == {
        "available": False,
        "code": "community_table_empty",
        "source": "community_table",
        "message": "Community 表暂无社区档案，本次不生成社区风险排名。",
    }

    result = service.generate_community_risk_map({"temperature": 35})

    assert result["data_available"] is True
    assert result["ranking_mode"] == "exploratory_geospatial_screening"
    assert result["ranking_status"] == "available"
    assert len(result["map_data"]["features"]) == 16
    assert len(result["rankings"]) == 16
    assert result["summary"]["data_available"] is True
    assert result["summary"]["ranked_communities"] == 16
    assert result["summary"]["total_communities"] == 16
    assert result["management_suggestions"] == []
    assert result["macro_weather"]["available"] is False


def test_community_query_failure_keeps_independent_exploratory_screening(
    app,
    db_session,
    monkeypatch,
):
    from core.db_models import Community

    query_type = type(Community.query)

    def fail_query(_query):
        raise RuntimeError("simulated Community query failure")

    monkeypatch.setattr(query_type, "all", fail_query)
    service = CommunityRiskService()

    assert service.community_profiles == {}
    assert service.community_profile_status["available"] is False
    assert service.community_profile_status["code"] == "community_query_failed"

    result = service.generate_community_risk_map({"temperature": 35})

    assert result["data_available"] is True
    assert result["ranking_mode"] == "exploratory_geospatial_screening"
    assert result["ranking_status"] == "available"
    assert len(result["map_data"]["features"]) == 16
    assert len(result["rankings"]) == 16
    assert result["summary"]["ranked_communities"] == 16
    assert result["summary"]["total_communities"] == 16


def test_generate_map_passes_lag_temperatures_to_dlnm(monkeypatch):
    service = _build_service_with_fixed_profile()
    captured = {}

    class StubDLNM:
        def calculate_rr(self, temperature, lag_temperatures=None):
            captured["temperature"] = temperature
            captured["lag_temperatures"] = lag_temperatures
            return 1.8, {}

    monkeypatch.setattr(
        "services.dlnm_risk_service.get_dlnm_service",
        lambda: StubDLNM()
    )

    result = service.generate_community_risk_map(
        _synthetic_current(10, lag_temperatures=[9, 8, 7])
    )

    assert captured["temperature"] == 10.0
    assert captured["lag_temperatures"] == [10.0, 9.0, 8.0, 7.0]
    assert result["macro_weather"]["lag_temperatures_used"] == 4


def test_offline_window_keeps_historical_metrics_null_and_renormalizes_weights(monkeypatch):
    service = _build_service_with_fixed_profile()

    class StubDLNM:
        def calculate_rr(self, temperature, lag_temperatures=None):
            return 1.8, {}

    monkeypatch.setattr(
        "services.dlnm_risk_service.get_dlnm_service",
        lambda: StubDLNM(),
    )

    result = service.generate_community_risk_map(_synthetic_current(35))
    row = result["rankings"][0]

    assert result["summary"]["historical_window_queried"] is False
    assert result["summary"]["matched_records"] is None
    assert result["summary"]["total_records"] is None
    assert result["summary"]["historical_component_available"] is False
    assert result["summary"]["median_uncertainty_index"] is None

    for field in (
        "observed_cases",
        "expected_cases",
        "sir",
        "ci_low",
        "ci_high",
        "smoothed_sir",
        "probability_exceed_baseline",
        "burden_percentile",
        "uncertainty_index",
    ):
        assert row[field] is None

    assert row["historical_component_available"] is False
    assert row["uncertainty_penalty"] == 1.0
    assert row["risk_weights"] == {
        "weather": 0.5625,
        "svi": 0.4375,
        "burden": 0.0,
    }
    assert row["risk_contributions"]["burden"] == 0.0
    assert row["matrix_score"] is None
    assert row["hotspot_category"] == "数据不足"

    recomputed = (
        row["risk_weights"]["weather"] * row["weather_hazard_score"]
        + row["risk_weights"]["svi"] * row["svi_percentile"]
    )
    assert abs(recomputed - row["risk_index"]) <= 0.2
    assert abs(
        row["risk_contributions"]["weather"]
        - row["risk_weights"]["weather"] * row["weather_hazard_score"]
    ) <= 0.02
    assert abs(
        row["risk_contributions"]["svi"]
        - row["risk_weights"]["svi"] * row["svi_percentile"]
    ) <= 0.02


def test_incomplete_known_communities_use_exploratory_public_gis_screening(
    app,
    db_session,
    monkeypatch,
):
    from config import COMMUNITY_COORDS_GCJ
    from core.db_models import Community

    # ORM 目前只包含三项基础画像；四项完整风险字段仍会保持缺失。
    db_session.add_all([
        Community(
            name=name,
            population=100 + index,
            elderly_ratio=0.30,
            chronic_disease_ratio=0.10,
        )
        for index, name in enumerate(COMMUNITY_COORDS_GCJ)
    ])
    db_session.commit()
    monkeypatch.setitem(app.config, "COMMUNITY_COORDS_GCJ", COMMUNITY_COORDS_GCJ)

    class FailingDLNM:
        def calculate_rr(self, *_args, **_kwargs):
            raise RuntimeError("simulated DLNM failure")

    monkeypatch.setattr(
        "services.dlnm_risk_service.get_dlnm_service",
        lambda: FailingDLNM(),
    )

    service = CommunityRiskService()
    assert service.community_profile_status["code"] == "insufficient_vulnerability_data"

    def fail_if_medical_records_are_queried(*_args, **_kwargs):
        raise AssertionError("探索性公开 GIS 筛查不应读取病历窗口")

    monkeypatch.setattr(service, "_collect_medical_counts", fail_if_medical_records_are_queried)
    result = service.generate_community_risk_map({"temperature": 35})

    assert result["ranking_mode"] == "exploratory_geospatial_screening"
    assert result["ranking_status"] == "available"
    assert result["data_status"]["code"] == "exploratory_geospatial_screening"
    assert result["summary"]["ranking_mode"] == "exploratory_geospatial_screening"
    assert result["summary"]["ranked_communities"] == 16
    assert result["summary"]["unranked_communities"] == 0
    assert result["summary"]["ranking_unique_cells"] == 8
    assert result["summary"]["evidence_coverage_ratio"] == 1.0
    assert result["summary"]["matched_records"] is None
    assert result["summary"]["total_expected_excess"] is None
    assert result["macro_weather"]["used_in_ranking"] is False
    assert result["macro_weather"]["available"] is False
    assert result["impact_likelihood_matrix"]["data_available"] is False
    assert result["layers"]["risk_index"] == []
    assert result["layers"]["hotspot"] == []
    assert result["equity_stratification"]["quartiles"] == []
    assert result["equity_stratification"]["priority_communities"] == []
    assert result["management_suggestions"] == []
    assert len(result["map_data"]["features"]) == 16

    clinical_fields = (
        "risk_score",
        "risk_index",
        "weather_hazard_score",
        "vulnerability_index",
        "population",
        "elderly_ratio",
        "chronic_disease_ratio",
        "expected_excess_visits",
        "observed_cases",
        "expected_cases",
        "sir",
        "ci_low",
        "ci_high",
        "smoothed_sir",
        "probability_exceed_baseline",
        "uncertainty_index",
        "hotspot_category",
        "matrix_score",
    )
    for row in result["rankings"]:
        assert row["ranking_mode"] == "exploratory_geospatial_screening"
        assert row["ranking_eligible"] is True
        assert row["screening_score"] is not None
        assert row["screening_level"] in {"Q1", "Q2", "Q3", "Q4"}
        assert row["cell_id"].startswith("h28v06-")
        assert row["raw_values"]["q3_coverage_pct"] > 0
        assert row["coordinate_available"] is True
        assert row["risk_weights"] == {}
        assert row["risk_contributions"] == {}
        assert row["hazard_formula"] is None
        for field_name in clinical_fields:
            assert row[field_name] is None

    # 同一原生 MODIS 网格共享同一证据值，并保持并列名次。
    rows_by_cell = {}
    for row in result["rankings"]:
        rows_by_cell.setdefault(row["cell_id"], []).append(row)
    shared_cell_rows = next(rows for rows in rows_by_cell.values() if len(rows) > 1)
    assert len({row["screening_score"] for row in shared_cell_rows}) == 1
    assert len({row["rank"] for row in shared_cell_rows}) == 1
    assert all(row["is_tied"] is True for row in shared_cell_rows)

    omitted_fields = set(result["summary"]["omitted_fields"])
    assert {
        "population",
        "chronic_disease_ratio",
        "green_space_ratio",
        "heat_island_index",
        "medical_accessibility",
        "baseline_visits",
        "medical_records",
    } <= omitted_fields


def test_exploratory_screening_works_without_database_profiles_or_weather(
    app,
    db_session,
    monkeypatch,
):
    """规范坐标足以驱动公开筛查，不依赖 Community 行、天气或 DLNM。"""
    from config import COMMUNITY_COORDS_GCJ
    from core.db_models import Community

    db_session.query(Community).delete()
    db_session.commit()
    monkeypatch.setitem(app.config, "COMMUNITY_COORDS_GCJ", COMMUNITY_COORDS_GCJ)
    monkeypatch.setattr(
        "services.dlnm_risk_service.get_dlnm_service",
        lambda: (_ for _ in ()).throw(AssertionError("纯 GIS 筛查不应加载 DLNM")),
    )

    service = CommunityRiskService()
    result = service.generate_exploratory_geospatial_screening()

    assert service.community_profiles == {}
    assert result["ranking_mode"] == "exploratory_geospatial_screening"
    assert result["ranking_status"] == "available"
    assert result["summary"]["ranked_communities"] == 16
    assert len(result["rankings"]) == 16
    assert result["macro_weather"] == {
        "available": False,
        "temperature": None,
        "rr": None,
        "lag_temperatures_used": 0,
        "used_in_ranking": False,
        "role": "unavailable",
    }
    assert result["ranking_metadata"]["weather_context_available"] is False


def test_exploratory_bundle_failure_keeps_screening_mode_and_reason(
    app,
    db_session,
    monkeypatch,
):
    """证据包失败必须显示真实原因，不能退回七字段误诊。"""
    from config import COMMUNITY_COORDS_GCJ
    from core.db_models import Community

    db_session.query(Community).delete()
    db_session.commit()
    monkeypatch.setitem(app.config, "COMMUNITY_COORDS_GCJ", COMMUNITY_COORDS_GCJ)
    monkeypatch.setattr(
        "services.community_vulnerability_evidence.build_exploratory_rankings",
        lambda names: {
            "status": "unavailable",
            "rankings": [],
            "metadata": {
                "requested_community_count": len(list(names)),
                "reason_code": "bundle_unreadable",
                "reason": "冻结证据包无法读取。",
                "excluded_communities": [],
                "omitted_fields": [],
            },
        },
    )

    result = CommunityRiskService().generate_exploratory_geospatial_screening()

    assert result["ranking_mode"] == "exploratory_geospatial_screening"
    assert result["ranking_status"] == "unavailable"
    assert result["rankings"] == []
    assert result["summary"]["ranked_communities"] == 0
    assert result["summary"]["total_communities"] == 16
    assert result["ranking_metadata"]["reason_code"] == "bundle_unreadable"
    assert "冻结证据包无法读取" in result["methodology"][0]
    assert all("完整性门" not in line for line in result["methodology"])


def test_partial_exploratory_screening_keeps_excluded_community_visible(
    app,
    db_session,
    monkeypatch,
):
    """部分证据失败时保留灰色未排名行及逐社区原因。"""
    from config import COMMUNITY_COORDS_GCJ
    from core.db_models import Community
    from services.community_vulnerability_evidence import build_exploratory_rankings

    names = list(COMMUNITY_COORDS_GCJ)[:2]
    db_session.query(Community).delete()
    db_session.commit()
    monkeypatch.setitem(
        app.config,
        "COMMUNITY_COORDS_GCJ",
        {name: COMMUNITY_COORDS_GCJ[name] for name in names},
    )
    partial = build_exploratory_rankings([names[0]])
    partial["status"] = "partial"
    partial["metadata"].update({
        "requested_community_count": 2,
        "excluded_community_count": 1,
        "excluded_communities": [{
            "community": names[1],
            "reason_code": "missing_required_evidence",
            "reason": "所在网格缺少必需证据。",
            "invalid_fields": ["q3_coverage_pct"],
        }],
    })
    monkeypatch.setattr(
        "services.community_vulnerability_evidence.build_exploratory_rankings",
        lambda _names: partial,
    )

    result = CommunityRiskService().generate_exploratory_geospatial_screening()

    assert result["ranking_status"] == "partial"
    assert result["summary"]["ranked_communities"] == 1
    assert result["summary"]["unranked_communities"] == 1
    assert len(result["rankings"]) == 2
    excluded = next(row for row in result["rankings"] if not row["ranking_eligible"])
    assert excluded["community"] == names[1]
    assert excluded["rank"] is None
    assert excluded["screening_score"] is None
    assert excluded["screening_color"] == "#94a3b8"
    assert excluded["invalid_fields"] == ["q3_coverage_pct"]
    assert "缺少必需证据" in excluded["data_message"]
    assert len(result["map_data"]["features"]) == 1


def test_ranking_input_signature_tracks_bundle_profiles_and_coordinates(
    app,
    db_session,
    monkeypatch,
):
    """证据包或社区坐标变化后不得继续命中旧排名缓存。"""
    from config import COMMUNITY_COORDS_GCJ
    from core.db_models import Community

    db_session.query(Community).delete()
    db_session.commit()
    coords = dict(COMMUNITY_COORDS_GCJ)
    monkeypatch.setitem(app.config, "COMMUNITY_COORDS_GCJ", coords)
    monkeypatch.setattr(
        "services.community_vulnerability_evidence.get_evidence_bundle_sha256",
        lambda: "bundle-a",
    )
    service = CommunityRiskService()
    signature_a = service.get_ranking_input_signature()

    first_name = next(iter(coords))
    changed_coords = dict(coords)
    changed_coords[first_name] = [coords[first_name][0] + 0.001, coords[first_name][1]]
    monkeypatch.setitem(app.config, "COMMUNITY_COORDS_GCJ", changed_coords)
    signature_coordinate_changed = service.get_ranking_input_signature()

    monkeypatch.setattr(
        "services.community_vulnerability_evidence.get_evidence_bundle_sha256",
        lambda: "bundle-b",
    )
    signature_bundle_changed = service.get_ranking_input_signature()

    assert len({signature_a, signature_coordinate_changed, signature_bundle_changed}) == 3


def test_mode_b_screening_propagates_spatial_fusion_and_public_facilities(app, db_session):
    """验证模式 B 同格同值，两图和辅助试算分开传递。"""
    import json
    import pytest
    from config import COMMUNITY_COORDS_GCJ
    from core.db_models import Community
    from core.status_content import FORBIDDEN_TERMS

    db_session.query(Community).delete()
    # 故意仅填充基础 4 栏并留空 4 项社区级档案字段 -> 必须 fail-closed 转入模式 B
    for idx, (name, coords) in enumerate(COMMUNITY_COORDS_GCJ.items()):
        db_session.add(
            Community(
                name=name,
                location="都昌",
                longitude=coords[0],
                latitude=coords[1],
                population=900 + idx * 50,
                elderly_ratio=0.18,
                chronic_disease_ratio=0.12,
                vulnerability_index=0.45,
                risk_level="中等",
            )
        )
    db_session.commit()

    service = CommunityRiskService()
    result = service.generate_community_risk_map(
        _synthetic_current(35.0, humidity=65.0, aqi=45.0, wind_speed_ms=2.0, is_mock=False)
    )

    assert result["ranking_mode"] == "exploratory_geospatial_screening"
    assert result["ranking_metadata"]["clinical_outputs_enabled"] is False
    assert (
        result["ranking_metadata"]["boundary_disclaimer"]
        == "约 1 km 网格只供历史筛查，不能判断个人健康或实际路程"
    )
    assert result["summary"]["boundary_disclaimer"] == result["ranking_metadata"]["boundary_disclaimer"]
    assert result["summary"]["pop_count_is_proxy"] is True
    assert result["ranking_metadata"]["leave_one_out_rank_stability"]["evaluated_cell_count"] == 1606

    # 公开设施图层单独放在 map_data['public_facilities'] 与 ranking_metadata['public_facilities']，不混入 16 村特征
    assert len(result["map_data"]["features"]) == 16
    facilities = result["map_data"]["public_facilities"]
    assert len(facilities) == 7
    reference_points = result["ranking_metadata"]["public_facilities"]
    assert reference_points["verified_facility_count"] == reference_points["facility_count"] == 7
    assert reference_points["facilities"] == facilities
    for fac in facilities:
        assert fac["coordinate_verified"] is True
        assert 115.0 < fac["lon_gcj02"] < 117.5
        assert 28.5 < fac["lat_gcj02"] < 30.2
        assert "公共参考点，只核对了位置，不代表服务能力。" == fac["public_facility_notice"]

    # 双轴图层与每村融合指标必须完整透传，同时临床就诊指标严格维持 None
    assert len(result["layers"]["hvi_intensity"]) == 16
    assert len(result["layers"]["risk_burden"]) == 16
    by_name = {item["community"]: item for item in result["rankings"]}
    assert result["ranking_metadata"]["water_lst_correction"]["used_for_primary"] is False
    assert result["ranking_metadata"]["network_accessibility_summary"]["reference_only"] is True
    assert result["ranking_metadata"]["dual_axis_summary"]["overlap"]["100"] == 17
    assert by_name["庙北吴村"]["hvi_intensity_score"] == pytest.approx(57.22466)
    assert by_name["庙北吴村"]["risk_burden_score"] == pytest.approx(92.30466)
    assert by_name["庙北吴村"]["dual_axis_profile"] == "两图排名相同"
    assert by_name["伍家湾村"]["dual_axis_profile"] == "估计量图排名靠前"
    assert by_name["吴家仓"]["dual_axis_profile"] == "占比图排名靠前"
    assert result["summary"]["ranking_unique_cells"] == 8

    # 以原值独立复算，不把邻近距离、七点试算、水面拟合重复计入。
    cells = {}
    for feature in result["map_data"]["features"]:
        props = feature["properties"]
        row = by_name[props["name"]]
        assert props["comparison_status"] == "eligible"
        assert props["population_source"] == "ASPECT_2020_65plus_band"
        raw = row["raw_values"]
        day = min(max((raw["q3_lst_c_mean"] - 29) / 10, 0), 1)
        night = min(max((props["night_lst_c"] - 23) / 4, 0), 1)
        built = min(max(props["built_up_pct"] / 50, 0), 1)
        tree = 1 - raw["tree_cover_pct"] / 100
        common = 20 * (day + night) + 10 * (built + tree)
        share = min(max((raw["age65_share_pct"] - 5) / 21, 0), 1)
        band = props["age65_amount_band"]
        assert type(band) is int and 0 <= band <= 20
        assert props["amount01"] == band / 20
        assert props["hvi_intensity_score"] == pytest.approx(common + 40 * share)
        assert props["risk_burden_score"] == pytest.approx(common + 2 * band)
        keys = ("hvi_intensity_score", "risk_burden_score", "night_lst_c", "age65_amount_band",
                "hvi_intensity_rank", "risk_burden_rank", "hvi_intensity_rank_county", "risk_burden_rank_county")
        values = tuple(props[key] for key in keys)
        assert values == tuple(row[key] for key in keys)
        assert cells.setdefault(props["cell_id"], values) == values
    assert len(cells) == 8

    assert by_name["吴家仓"]["poyang_shoreline_flag"] is True
    assert by_name["吴家仓"]["lst_water_adjusted_c"] > by_name["吴家仓"]["raw_values"]["q3_lst_c_mean"]
    assert by_name["徐家咀"]["detour_ratio"] >= 1.0
    assert by_name["徐家咀"]["nearest_facility_drive_min"] > 0
    assert by_name["徐家咀"]["nearest_facility_ebike_min"] >= by_name["徐家咀"]["nearest_facility_drive_min"]
    assert 0.0 <= by_name["徐家咀"]["e2sfca_score"] <= 100.0
    for item in result["rankings"]:
        assert item["pop_count_is_proxy"] is True
        assert item["expected_excess_visits"] is None
        assert item["expected_cases"] is None
        assert item["observed_cases"] is None

    serialized = json.dumps(result, ensure_ascii=False).lower()
    for term in (*FORBIDDEN_TERMS, "高老龄占比孤立村", "镇中心高热人口密集格", "水体校正村"):
        assert term.lower() not in serialized


def test_mode_a_orthogonal_non_compensatory_decouples_vi_and_fails_closed_on_weather(
    app,
    db_session,
    monkeypatch,
):
    """验证模式 A 根除 VI/6*Excess 多重计权、采用正交非补偿计分，且模拟或缺失天气时 fail-closed。"""
    import json
    import pytest
    from config import COMMUNITY_COORDS_GCJ
    from core.status_content import FORBIDDEN_TERMS

    service = CommunityRiskService()
    names = list(COMMUNITY_COORDS_GCJ.keys())[:4]
    profiles = {}
    for idx, name in enumerate(names):
        lon, lat = COMMUNITY_COORDS_GCJ[name]
        # 前两社区仅 elderly_ratio 与 vulnerability_index 不同，baseline_visits 完全一致，用于校验解耦
        is_pair = idx < 2
        profiles[name] = {
            "id": idx + 1,
            "name": name,
            "location": "都昌",
            "latitude": lat,
            "longitude": lon,
            "coordinate_available": True,
            "coordinate_status": "available",
            "coordinate_source": "test",
            "coordinate_message": "ok",
            "population": 1200 if is_pair else 900 + idx * 300,
            "elderly_ratio": 0.12 if idx == 0 else (0.42 if idx == 1 else 0.20 + idx * 0.05),
            "chronic_disease_ratio": 0.10 if is_pair else 0.12 + idx * 0.03,
            "vulnerability_index": 0.25 if idx == 0 else (0.85 if idx == 1 else 0.45 + idx * 0.1),
            "risk_level": "中等",
            "green_space_ratio": 0.30 if is_pair else 0.20 + idx * 0.05,
            "heat_island_index": 0.40 if is_pair else 0.35 + idx * 0.08,
            "medical_accessibility": 0.65 if is_pair else 0.50 + idx * 0.07,
            "baseline_visits": 15.0 if is_pair else 12.0 + idx * 2.0,
            "uses_proxy_values": False,
        }
    service.community_profiles = profiles
    monkeypatch.setattr(service, "_load_community_profiles", lambda: None)

    live_weather = _synthetic_current(35.5, humidity=72.0, aqi=55.0, wind_speed_ms=2.0, is_mock=False)
    res_a = service.generate_community_risk_map(live_weather)
    assert res_a["data_available"] is True
    assert len(res_a["rankings"]) == 4

    by_name = {row["community"]: row for row in res_a["rankings"]}
    row_low_vi = by_name[names[0]]
    row_high_vi = by_name[names[1]]

    # 1. hazard_formula 中 VI 已完全解耦为 1.0，不随 elderly_ratio/vulnerability_index 变化
    assert row_low_vi["hazard_formula"]["vi"] == pytest.approx(1.0)
    assert row_high_vi["hazard_formula"]["vi"] == pytest.approx(1.0)
    assert row_low_vi["weather_hazard_score"] == pytest.approx(row_high_vi["weather_hazard_score"])

    # 2. 正交非补偿计分来自 core.normalization.compute_layer5_sys_prep，且已剔除 +6*Excess
    for row in res_a["rankings"]:
        comp = row["orthogonal_components"]
        assert comp["method"] == "core.normalization.compute_layer5_sys_prep"
        assert comp["double_counting_eliminated"] is True
        assert comp["legacy_6x_excess_removed"] is True
        assert row["sys_prep_score"] == pytest.approx(row["orthogonal_risk_index"])
        assert 0.0 <= row["orthogonal_risk_index"] <= 100.0
        assert row["score_role"] == "exploratory_community_action_priority"
        assert "全县门诊拟合校准不代表逐村或逐户就诊准确率" in row["claim_ceiling"]
        assert "impact_score" not in row

    # 3. 高脆弱度维度显式上升，在温和高温(29.5°C)下正交行动优先分严格高于同基线低脆弱社区
    assert row_high_vi["orthogonal_vulnerability_score"] > row_low_vi["orthogonal_vulnerability_score"]
    mild_res = service.generate_community_risk_map(
        _synthetic_current(29.5, humidity=65.0, aqi=45.0, wind_speed_ms=2.0, is_mock=False)
    )
    mild_by_name = {row["community"]: row for row in mild_res["rankings"]}
    assert mild_by_name[names[1]]["weather_hazard_score"] == pytest.approx(
        mild_by_name[names[0]]["weather_hazard_score"]
    )
    assert mild_by_name[names[1]]["orthogonal_risk_index"] > mild_by_name[names[0]]["orthogonal_risk_index"]

    # 4. 禁止无禁用词与跨村准确度夸大表述
    serialized = json.dumps(res_a, ensure_ascii=False).lower()
    for term in FORBIDDEN_TERMS:
        assert term.lower() not in serialized

    # 5. 缺失或模拟天气严格 fail-closed，绝不静默代填 20.0°C
    for bad_weather in (None, {}, {**live_weather, "is_mock": True}):
        stopped = service.generate_community_risk_map(bad_weather)
        assert stopped["data_available"] is False
        assert stopped["data_status"]["code"] == "weather_unavailable"
        assert stopped["rankings"] == []



def test_legacy_community_columns_are_excluded_without_provenance(app, db_session, monkeypatch):
    '''旧管理端导入的数字不进入居民页面。即使填满表面缺项也不能当作人口分母。'''
    from core.db_models import Community

    monkeypatch.delitem(app.extensions, "community_profile_summary", raising=False)
    db_session.query(Community).delete()
    community = Community(
        name="吴家仓", population=20, elderly_ratio=0.4,
        chronic_disease_ratio=0.5, vulnerability_index=1.5, risk_level="高",
    )
    for key in ("green_space_ratio", "medical_accessibility", "heat_island_index", "baseline_visits"):
        setattr(community, key, 0.5)
    db_session.add(community)
    db_session.commit()

    service = CommunityRiskService()
    profile = service.community_profiles["吴家仓"]
    for key in (*service.REQUIRED_RISK_PROFILE_FIELDS, "vulnerability_index", "risk_level"):
        assert profile[key] is None
    assert profile["population_verified"] is False
    display = service.get_community_profile("吴家仓")
    assert display["population"] is None and display["population_verified"] is False
    assert "不能用作分母" in display["population_notice"]
    assert "_archive_display" not in display
    display.update(green_space_ratio=0.4, heat_island_index=0.5, medical_accessibility=0.6, baseline_visits=5)
    readiness = service._profile_readiness(display)
    assert not readiness["ready"] and "来源未核验" in readiness["message"]
    assert service.calculate_vulnerability_index(display)["vulnerability_index"] is None
    result = service.generate_community_risk_map({})
    assert result["ranking_mode"] == "exploratory_geospatial_screening"
    assert all(row["population"] is None for row in result["rankings"])
    assert result["summary"]["baseline_rate_per_person_day"] is None


def test_verified_community_summary_does_not_supply_missing_clinical_baseline(app, db_session, monkeypatch):
    '''切换来源后采用独立社区汇总，保留统计时间。来源撤销后不得复用旧值。'''
    from core.db_models import Community

    db_session.query(Community).delete()
    db_session.add(Community(name="吴家仓", population=20, elderly_ratio=0.8, chronic_disease_ratio=0.9))
    db_session.commit()
    packet = {
        "community": "吴家仓", "scope": "residents", "verified": True, "population": 702,
        "as_of": "2020-12-01", "available_at": "2021-01-02T08:00:00+08:00",
        "indicators": {"elderly_ratio": 0.27, "chronic_disease_ratio": 0.11,
                       "medical_accessibility": 44, "env_quality_score": 88},
    }
    monkeypatch.setitem(app.extensions, "community_profile_summary", lambda *_: packet)
    service = CommunityRiskService()
    profile = service.get_community_profile("吴家仓")
    assert profile["population"] == 702
    assert profile["population_verified"] is True
    assert profile["population_as_of"] == "2020-12-01"
    assert profile["medical_accessibility"] == 0.44
    assert profile["elderly_ratio"] == 0.27 and profile["chronic_disease_ratio"] == 0.11
    assert profile["green_space_ratio"] is None and profile["heat_island_index"] is None
    assert profile["baseline_visits"] is None and not profile["profile_readiness"]["ready"]
    initial = service.get_ranking_input_signature()
    packet["indicators"] = None
    assert service.get_ranking_input_signature() != initial
    assert service.community_profiles["吴家仓"]["population"] == 702
    assert service.get_community_profile("吴家仓")["elderly_ratio"] is None
    packet["scope"] = "visits"
    assert service.get_community_profile("吴家仓")["population_verified"] is False
    assert service.community_profiles["吴家仓"]["population"] is None
    assert service.get_all_communities()[0]["population_verified"] is False

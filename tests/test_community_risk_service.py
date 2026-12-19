# -*- coding: utf-8 -*-

import math

import pytest

from services.community_risk_service import CommunityRiskService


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
        "Intensity=max(WeatherRR-1,0)×VI; "
        "Hazard=clip((1-exp(-Intensity/Efold))×100,0,100); "
        "ExcessVisits=Intensity×BaselineVisits"
    )
    assert set(formula) == {
        "expression",
        "weather_rr",
        "vi",
        "baseline_visits",
        "excess_intensity",
        "excess",
        "efold",
        "hazard",
    }
    assert formula["efold"] == 1.2

    recomputed_intensity = max(formula["weather_rr"] - 1.0, 0.0) * formula["vi"]
    recomputed_excess = recomputed_intensity * formula["baseline_visits"]
    recomputed_hazard = min(
        100.0,
        max(0.0, (1.0 - math.exp(-recomputed_intensity / formula["efold"])) * 100.0),
    )
    assert math.isclose(formula["excess_intensity"], recomputed_intensity, rel_tol=0, abs_tol=1e-12)
    assert math.isclose(formula["excess"], recomputed_excess, rel_tol=0, abs_tol=1e-12)
    assert math.isclose(formula["hazard"], recomputed_hazard, rel_tol=0, abs_tol=1e-12)
    assert elevated["normalized_score"] == round(formula["hazard"], 1)


def test_baseline_visits_estimation_scales_with_population():
    service = CommunityRiskService()

    small = service._estimate_baseline_visits(20)
    large = service._estimate_baseline_visits(200)

    assert large > small
    assert large == 6.0


def test_default_community_proxies_are_reproducible_across_instances():
    first_service = CommunityRiskService()
    second_service = CommunityRiskService()

    assert first_service.community_profiles == second_service.community_profiles
    assert first_service.community_profile_status["code"] == "offline_demo"


def test_default_community_proxies_are_stable_and_distinct():
    service = CommunityRiskService()
    first = service.community_profiles["牛家垄周村"]
    second = service.community_profiles["岭背徐村"]

    proxy_fields = (
        "latitude",
        "longitude",
        "green_space_ratio",
        "heat_island_index",
        "medical_accessibility",
    )
    assert tuple(first[field] for field in proxy_fields) != tuple(
        second[field] for field in proxy_fields
    )

    for profile in (first, second):
        assert 29.26 <= profile["latitude"] <= 29.36
        assert 116.19 <= profile["longitude"] <= 116.22
        assert profile["spatial_source"] == "gis_1km_grid"
        assert 0.0 <= profile["green_space_ratio"] <= 1.0
        assert 0.0 <= profile["heat_island_index"] <= 1.0
        assert 0.0 <= profile["medical_accessibility"] <= 1.0


def test_empty_community_table_fails_closed_in_flask_app_context(app, db_session):
    service = CommunityRiskService()

    assert service.community_profiles == {}
    assert service.community_profile_status == {
        "available": False,
        "code": "community_table_empty",
        "source": "community_table",
        "message": "Community 表暂无社区档案，本次不生成社区风险排名。",
    }

    result = service.generate_community_risk_map({"temperature": 35})

    assert result["data_available"] is False
    assert result["data_status"]["code"] == "community_table_empty"
    assert result["map_data"]["features"] == []
    assert result["rankings"] == []
    assert result["summary"]["data_available"] is False
    assert result["summary"]["data_status"] == "community_table_empty"
    assert result["summary"]["total_communities"] == 0
    assert result["management_suggestions"] == []


def test_community_query_failure_fails_closed_in_flask_app_context(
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

    assert result["data_available"] is False
    assert result["data_status"]["code"] == "community_query_failed"
    assert result["map_data"]["features"] == []
    assert result["rankings"] == []
    assert result["summary"]["data_status"] == "community_query_failed"
    assert result["summary"]["total_communities"] == 0


@pytest.mark.parametrize('weather', [{}, {'temperature': False}, {'temperature': 'NaN'}])
def test_generate_map_requires_measured_temperature(monkeypatch, weather):
    service = _build_service_with_fixed_profile()
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service',
                        lambda: pytest.fail('无有效气温时不应加载模型'))
    with pytest.raises(ValueError, match='气温'):
        service.generate_community_risk_map(weather)


@pytest.mark.parametrize('observed', [10, '0'])
def test_generate_map_passes_lag_temperatures_to_dlnm(monkeypatch, observed):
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
        {"temperature": observed, "lag_temperatures": [9, 8, 7]}
    )

    assert captured["temperature"] == float(observed)
    assert captured["lag_temperatures"] == [float(observed), 9.0, 8.0, 7.0]
    assert result["macro_weather"]["lag_temperatures_used"] == 4
    categories = [item['category'] for item in result['management_suggestions']]
    assert ('防寒措施' in categories) == (float(observed) < 5)


def test_no_records_keep_historical_metrics_null_and_renormalize_weights(monkeypatch):
    service = _build_service_with_fixed_profile()

    class StubDLNM:
        def calculate_rr(self, temperature, lag_temperatures=None):
            return 1.8, {}

    monkeypatch.setattr(
        "services.dlnm_risk_service.get_dlnm_service",
        lambda: StubDLNM(),
    )

    result = service.generate_community_risk_map({"temperature": 35})
    row = result["rankings"][0]

    assert result["summary"]["matched_records"] == 0
    assert result["summary"]["total_records"] == 0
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


def test_nested_app_contexts_only_read_their_database():
    from flask import Flask
    from core.db_models import Community
    from core.extensions import db
    from services.community_risk_service import get_community_service

    def app_for(name):
        app = Flask(name)
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
        db.init_app(app)
        with app.app_context():
            db.create_all()
            db.session.add(Community(name=name))
            db.session.commit()
        return app

    first, second = app_for('甲村'), app_for('乙村')
    with first.app_context():
        service = get_community_service()
        assert set(service.community_profiles) == {'甲村'}
        with second.app_context():
            assert set(get_community_service().community_profiles) == {'乙村'}
        assert get_community_service() is service
        assert set(service.community_profiles) == {'甲村'}
    assert get_community_service().community_profile_status['code'] == 'offline_demo'


def test_single_community_endpoints_only_query_the_requested_name(app, db_session):
    from sqlalchemy import event
    from core.db_models import Community
    from core.extensions import db
    from services.health_risk_service import HealthRiskService

    db_session.add_all(Community(name=f'社区{i}', population=1000) for i in range(50))
    db_session.commit()
    queries = []

    def record_select(_conn, _cursor, statement, parameters, *_args):
        if 'FROM communities' in statement:
            queries.append((statement, parameters))

    engine = db.engine
    event.listen(engine, 'before_cursor_execute', record_select)
    try:
        response = app.test_client().get('/api/v1/community/vulnerability/社区7')
        assert response.get_json()['community']['name'] == '社区7'
        assert len(queries) == 1 and '社区7' in queries[0][1]
        queries.clear()
        with app.app_context():
            assert HealthRiskService()._build_community_context('社区8')['population'] == 1000
        assert len(queries) == 1 and '社区8' in queries[0][1]
    finally:
        event.remove(engine, 'before_cursor_execute', record_select)

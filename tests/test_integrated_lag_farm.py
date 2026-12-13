"""仅用合成序列和公开曲线核对日历、门控、社区服务和缓存。"""
from itertools import product
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from core.time_utils import utcnow
from services import dlnm_risk_service as dlnm
from services.community_risk_cache import _build_cache_key, build_community_risk_cache_params
from services.community_risk_service import CommunityRiskService


PROFILE = Path(__file__).resolve().parents[1] / "data/models/final_single_model_ar1_profile.json"


def _known_curve():
    # 合成曲线只有两个取值，便于独立手算各个 lag 的权重。
    service = dlnm.DLNMRiskService(use_profile=False)
    service.model_trained = True
    service.mmt = 20
    service._get_base_rr = lambda t: 2.0 if t == 0 else 1.0
    return service


@pytest.mark.parametrize("bad", [None, True, False, np.bool_(False), float("nan"), float("inf"), -91, 61, "x", 10**500])
def test_missing_day_cannot_move_later_reading_into_nearer_slot(bad):
    service = _known_curve()
    rr, detail = service.calculate_rr(30, [30, bad, 0])
    assert rr == pytest.approx((0.40 * 1 + 0.15 * 2) / 0.55)
    assert detail["lag_used_indices"] == [0, 2]
    assert (detail["lag_valid_days"], detail["lag_missing_days"]) == (2, 1)
    assert service.calculate_rr(bad)[0] is None
    assert service.calculate_reference_rr(bad)[0] is None


def test_heat_and_cold_all_missingness_patterns_use_original_indices():
    service = _known_curve()
    for current, weights in (
        (30, (40, 25, 15, 10, 5, 3, 1.5, 0.5)),
        (10, (3, 5, 7, 9, 10, 10, 10, 9, 8, 7, 6, 5, 4, 3, 4)),
    ):
        for flags in product((False, True), repeat=len(weights)-1):
            indices = [i for i, present in enumerate(flags, 1) if present]
            lag_values = [None] + [0 if present else None for present in flags] + [0]
            rr, detail = service.calculate_rr(current, lag_values)
            eligible_weight = sum(weights[i] for i in indices)
            expected = 1 + eligible_weight / (weights[0] + eligible_weight)
            assert rr == pytest.approx(expected)
            assert detail["lag_used_indices"] == ([0] + indices if indices else [])
            assert detail["lag_outside_window_days"] == 1
            assert detail["lag_weighting_applied"] == bool(indices)


def test_reference_and_profile_inputs_never_trigger_file_training(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("推断构造不得触发读表或训练")

    monkeypatch.setattr(pd, "read_csv", forbidden)
    monkeypatch.setattr(pd, "read_excel", forbidden)
    monkeypatch.setattr(dlnm.DLNMRiskService, "_train_model", forbidden)
    monkeypatch.setenv("MEDICAL_DATA_PATH", str(tmp_path / "unused_sheet.xlsx"))
    service = dlnm.DLNMRiskService(use_profile=True, profile_path=PROFILE)
    assert service.profile_loaded
    assert service.seasonal_baseline == {}
    assert service.percentiles == {}
    assert service.get_risk_thresholds()["temperature_threshold_source"] == "fixed_reference"
    for temperature in (-3, 0, 23.8, 33):
        base, _ = service.calculate_rr(temperature)
        rr, detail = service.calculate_rr(temperature, [temperature, None, 32, 0])
        assert base is not None and rr == base
        assert detail["lag_used_indices"] == []
        assert detail["lag_weighting_applied"] is False
    for temperature in (-3.01, 33.01, 38):
        rr, detail = service.calculate_rr(temperature)
        assert rr is None and detail["reason"] == "outside_profile_range"
        assert detail["profile_range_c"] == [-3, 33]
        assert service.calculate_attributable_fraction(temperature)["af"] is None
    assert service.identify_extreme_weather_events(38)
    missing = dlnm.DLNMRiskService(use_profile=True, profile_path=tmp_path / "missing.json")
    assert missing.calculate_rr(24)[1]["reason"] == "model_unavailable"
    assert missing.calculate_reference_rr(24)[1]["status"] == "research_only"


def _daily_tables():
    days = pd.date_range("2024-01-01", periods=85).strftime("%Y-%m-%d")
    weather = pd.DataFrame({"date": days, "tmean": [i % 24 + 5 for i in range(len(days))]})
    visits = pd.DataFrame({"date": days, "cases_60plus_dedup": [i % 4 for i in range(len(days))]})
    return weather, visits


def test_daily_training_uses_calendar_offsets_and_never_inserts_unreported_zeros():
    weather, visits = _daily_tables()
    service = dlnm.DLNMRiskService.from_daily_aggregates(weather.drop(index=22), visits.drop(index=60))
    assert service.model_trained
    actual = set(service._merge_data()["date"].dt.strftime("%Y-%m-%d"))
    assert actual == {d for i, d in enumerate(weather["date"]) if i >= 14 and not 22 <= i <= 36 and i != 60}
    assert len(service.elderly_daily_visits) == 84


@pytest.mark.parametrize("issue", ["extra_field", "duplicate", "negative", "non_integer", "boolean", "invalid_day", "temperature"])
def test_daily_aggregate_inputs_reject_invalid_or_non_aggregate_data(issue):
    weather, visits = _daily_tables()
    if issue == "extra_field":
        visits["forbidden_field"] = "unused"
    elif issue == "duplicate":
        weather.loc[1, "date"] = weather.loc[0, "date"]
    elif issue == "negative":
        visits.loc[0, "cases_60plus_dedup"] = -1
    elif issue == "non_integer":
        visits["cases_60plus_dedup"] = 4.5
    elif issue == "boolean":
        visits["cases_60plus_dedup"] = False
    elif issue == "invalid_day":
        visits.loc[2, "date"] = "2024-02-30"
    else:
        weather.loc[0, "tmean"] = 73
    with pytest.raises(ValueError):
        dlnm.DLNMRiskService.from_daily_aggregates(weather, visits)


@pytest.mark.parametrize("alias", ["lag_temperatures", "temperature_lags", "temperature_history", "historical_temperatures"])
def test_community_adapter_preserves_gaps_and_explicit_day_origin(monkeypatch, alias):
    service = object.__new__(CommunityRiskService)
    model = _known_curve()
    monkeypatch.setattr(dlnm, "get_dlnm_service", lambda: model)
    sample = {alias: [30, None, 0], "lag_start_day": 0}
    assert service._evaluate_macro_rr(sample, 30) == pytest.approx((1 + 0.15 / 0.55, 2))
    assert service._extract_lag_temperatures({alias: [None, 0]}, 30) == [30, 0]
    assert service._extract_lag_temperatures({alias: [29, None, 0]}, 30) == [30, 29, None, 0]
    assert service._extract_lag_temperatures({alias: [30, 0], "lag_start_day": 1}, 30) == [30, 30, 0]
    assert service._extract_lag_temperatures({alias: [None, 0], "lag_start_day": 1}, 30) == [30, None, 0]
    assert service._extract_lag_temperatures({alias: [30, 0], "lag_start_day": True}, 30) is None
    model.curve_is_cumulative = True
    assert service._evaluate_macro_rr(sample, 30) == (1, 0)


def test_lag_positions_and_hazard_inputs_are_distinct_in_cache():
    base = {"temperature": 30, "lag_temperatures": [30, None, 0], "lag_start_day": 0}
    variants = [
        {}, {"lag_temperatures": [30, 0, None]}, {"lag_temperatures": [30, 0]},
        {"lag_start_day": 1}, {"is_mock": True}, {"pm25": 15}, {"air_quality_available": True},
        {"is_forecast": True}, {"temperature": 30.0001},
    ]
    keys = {_build_cache_key(build_community_risk_cache_params(weather_data={**base, **extra})) for extra in variants}
    assert len(keys) == len(variants)


def test_community_keeps_independent_weather_on_days_outside_curve(monkeypatch):
    service = CommunityRiskService()
    service.community_profiles = {
        "甲": {
            "name": "甲", "population": 100, "elderly_ratio": 0.3, "chronic_disease_ratio": 0.1,
            "green_space_ratio": 0.2, "heat_island_index": 0.6, "medical_accessibility": 0.6,
            "baseline_visits": 4.5,
        }
    }
    monkeypatch.setattr(dlnm, "get_dlnm_service", lambda: dlnm.DLNMRiskService(use_profile=True, profile_path=PROFILE))
    sample = {"temperature": 38, "humidity": 75, "wind_speed_ms": 2}
    assert service.generate_community_risk_map(sample)["data_available"] is False
    hot = service.generate_community_risk_map({
        **sample, "data_source": "QWeather", "observed_at": utcnow().isoformat(),
    })
    assert hot["macro_weather"]["rr"] is None
    assert hot["macro_weather"]["rr_available"] is False
    assert hot["summary"]["total_expected_excess"] is None
    row = hot["rankings"][0]
    assert row["weather_hazard_score"] == pytest.approx(row["orthogonal_weather_hazard"], abs=0.1)
    assert row["weather_hazard_score"] > 0
    assert row["expected_excess_visits"] is None and row["relative_index"] is None
    assert service.calculate_community_risk_score("甲", None)["normalized_score"] is None
    assert service.calculate_community_risk_score("甲", True)["normalized_score"] is None


def _test_profile():
    return {
        "name": "fixture_temp", "mmt": 20.0, "curve_is_cumulative": False,
        "max_lag": 2, "max_lag_cold": 2,
        "lag_weights": {"heat": [0.40, 0.25, 0.15], "cold": [0.03, 0.05, 0.07]},
        "curve": [
            {"temp": float(t), "rr": float(2 if t <= 5 else 1), "rr_low": 0.9, "rr_high": 2.1}
            for t in range(5, 36)
        ],
    }


def test_explicit_noncumulative_curve_uses_its_own_lag_weights(tmp_path):
    path = tmp_path / "reference.json"
    path.write_text(json.dumps(_test_profile()), encoding="utf-8")
    service = dlnm.DLNMRiskService(use_profile=True, profile_path=path)
    assert service.profile_loaded and not service.curve_is_cumulative
    assert service.calculate_rr(30)[1]["rr_low"] == 0.9
    for t, expected in [(30, 1 + 0.15 / 0.55), (10, 1 + 0.07 / 0.10)]:
        # 4 度落在此合成曲线之外，不能套用 5 度端点，也不能改变另一天的权重。
        rr, details = service.calculate_rr(t, [t, 4, 5])
        assert rr == pytest.approx(expected)
        assert details["lag_used_indices"] == [0, 2]
        assert details["rr_low"] is None and details["rr_high"] is None


@pytest.mark.parametrize("case", [
    "duplicate", "infinite", "reverse_ci", "partial_ci", "bad_temp", "bad_lag", "missing_weight",
    "negative_weight", "missing_mmt", "spoofed_legacy", "curve_extra_field", "bad_flag",
])
def test_unverified_profile_is_not_partially_loaded(tmp_path, case):
    profile = _test_profile()
    point = profile["curve"][0]
    if case == "duplicate":
        profile["curve"].append(point.copy())
    elif case == "infinite":
        point["rr"] = float("inf")
    elif case == "reverse_ci":
        point["rr_low"] = 2.1
    elif case == "partial_ci":
        point.pop("rr_high")
    elif case == "bad_temp":
        point["temp"] = True
    elif case == "bad_lag":
        profile["max_lag"] = -1
    elif case == "missing_weight":
        profile["lag_weights"].pop("heat")
    elif case == "negative_weight":
        profile["lag_weights"]["heat"][0] = -0.1
    elif case == "missing_mmt":
        profile.pop("mmt")
    elif case == "spoofed_legacy":
        profile["name"] = "final_single_model_ar1"
        profile["outcome_scope"] = "cases_60plus_dedup"
    elif case == "curve_extra_field":
        point["free_text"] = "rejected"
    else:
        profile["curve_is_cumulative"] = "false"

    path = tmp_path / "damaged.json"
    path.write_text(json.dumps(profile), encoding="utf-8")
    service = dlnm.DLNMRiskService(use_profile=True, profile_path=path)
    assert not service.profile_loaded and not service.model_trained
    assert service.calculate_rr(30)[0] is None


def test_sql_grouped_counts_keep_unmatched_rows_and_case_distinctions(app, db_session):
    from datetime import date, datetime, timedelta, timezone
    from core.db_models import MedicalRecord

    # 仅写入隔离测试库，覆盖本地午夜边界、重复社区、空值和筛选。
    service = object.__new__(CommunityRiskService)
    service.community_profiles = {"A": {}, "a": {}}
    start = datetime(2025, 4, 8, 16, tzinfo=timezone.utc)
    db_session.add_all([
        MedicalRecord(community=code, visit_time=start, disease_category="A")
        for code in ("A", "A", " A ", "a", "B", "", "   ", None, None)
    ])
    db_session.add_all([
        MedicalRecord(community="A", visit_time=start - timedelta(seconds=1), disease_category="A"),
        MedicalRecord(community="A", visit_time=start + timedelta(days=1), disease_category="A"),
        MedicalRecord(community="A", visit_time=start, disease_category="B"),
    ])
    db_session.flush()
    result = service._collect_medical_counts(date(2025, 4, 9), 1, disease_filter="A")
    assert result["counts_by_community"] == {"A": 3, "a": 1}
    assert result["matched_records"] == 4 and result["unmatched_records"] == 5
    assert result["total_records"] == 9


def test_offline_only_uses_same_day_rr_before_lag_weighting():
    """人工令滞后列显著偏高，单日基线仍只读第 0 列。"""
    service = dlnm.DLNMRiskService(use_profile=False, literature_weight=0.0)
    service.mmt = 23.0
    service.sample_counts = {30.25: 30, 30.75: 30}
    service.risk_surface = np.full((2, 15), 2.0)
    service.risk_surface[:, 0] = [1.0, 1.5]
    service._calculate_cumulative_rr(np.array([30.0, 30.5, 31.0]))
    assert service.temperature_rr[30.25] == 1.0
    assert service.temperature_rr[30.75] == 1.5
    assert service.cumulative_rr['heat_30.25'] > 1.0
    assert len(service.cumulative_rr) == 2


def test_offline_missing_months_and_absent_reference_are_not_neutralized():
    weather, visits = _daily_tables()
    model = dlnm.DLNMRiskService.from_daily_aggregates(weather, visits)
    assert model.model_trained
    assert model.risk_surface.shape[1] == model.max_lag_cold + 1
    assert set(model.seasonal_baseline) == {1, 2, 3}
    unsupported = dlnm.DLNMRiskService.from_daily_aggregates(
        weather.assign(tmean=[i % 2 for i in range(len(weather))]), visits,
    )
    assert not unsupported.model_trained
    assert unsupported.calculate_rr(1)[0] is None
    for weight in ('0.5', None, True, float('nan')):
        with pytest.raises(ValueError):
            dlnm.DLNMRiskService.from_daily_aggregates(weather, visits, literature_weight=weight)

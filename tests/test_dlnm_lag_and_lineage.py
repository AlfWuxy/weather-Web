# -*- coding: utf-8 -*-
"""DLNM 滞后去重、恒温不变量、置信区间透传与口径谱系回归测试。"""
import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from services.dlnm_risk_service import DLNMRiskService


PROJECT_ROOT = Path(__file__).resolve().parents[1]
AR1_PROFILE_PATH = PROJECT_ROOT / "data" / "models" / "final_single_model_ar1_profile.json"


def _make_noncumulative_service(mmt=22.0):
    svc = object.__new__(DLNMRiskService)
    svc.model_trained = True
    svc.profile_loaded = False
    svc.curve_is_cumulative = False
    svc.mmt = mmt
    svc.max_lag = 7
    svc.max_lag_cold = 14
    svc.literature_weight = 0.5
    svc.literature_priors = DLNMRiskService.literature_priors if hasattr(DLNMRiskService, "literature_priors") else None
    from services.dlnm_risk_service import LITERATURE_PRIORS

    svc.literature_priors = LITERATURE_PRIORS
    svc.rr_cap_single = LITERATURE_PRIORS["rr_caps"]["single_day_morbidity"]
    svc.rr_cap_cumulative = LITERATURE_PRIORS["rr_caps"]["cumulative_morbidity"]
    svc.percentiles = {"p1": 0.0, "p5": 3.0, "p10": 6.0, "p25": 12.0, "p50": 18.0, "p75": 25.0, "p90": 30.0, "p95": 33.0, "p99": 36.0}
    svc.temperature_rr = {round(float(t), 1): 1.0 + 0.02 * abs(t - mmt) for t in range(-5, 40)}
    svc.disease_specific_rr = {}
    svc.seasonal_baseline = {}
    svc.lag_weights = {}
    svc._calculate_lag_weights(pd.DataFrame())
    svc.outcome_scope = "cases_60plus_dedup"
    svc.is_cases_60plus_aligned = True
    svc.outcome_lineage = {"outcome_id": "cases_60plus_dedup"}
    svc.mmt_boundary_flag = False
    svc._profile_temp_grid = None
    svc._profile_rr_grid = None
    svc._profile_rr_low_grid = None
    svc._profile_rr_high_grid = None
    return svc


def test_ar1_profile_disables_lag_reweight_and_eliminates_cold_063_discount():
    """加载 cumulative allRRfit 校准曲线后，绝不二次套用 lag_weights 或产生冷端 0.63 打折。"""
    svc = DLNMRiskService(use_profile=True, profile_path=str(AR1_PROFILE_PATH))
    summary = svc.get_model_summary()

    assert summary["profile_loaded"] is True
    assert summary["curve_is_cumulative"] is True
    assert summary["has_confidence_interval"] is True
    assert summary["mmt"] == pytest.approx(23.8)
    assert summary["mmt_boundary_flag"] is False
    # 严禁将历史 elderly_cases AR(1) 曲线误标为 cases_60plus
    assert summary["outcome_scope"] == "elderly_cases_legacy"
    assert summary["is_cases_60plus_aligned"] is False
    assert "cases_60plus" not in summary["outcome_scope"]

    # 冷侧连续校验：MMT 两侧 23.7°C 与 23.9°C 不得出现 0.63 倍陡跌
    rr_below, bd_below = svc.calculate_rr(23.7, lag_temperatures=[23.7] * 8)
    rr_above, bd_above = svc.calculate_rr(23.9, lag_temperatures=[23.9] * 8)
    assert bd_below["lag_weighting_applied"] is False
    assert bd_below["lag_mode"] == "cumulative_allRRfit_no_reweight"
    assert bd_above["lag_mode"] == "cumulative_allRRfit_no_reweight"
    assert abs(rr_below - rr_above) < 0.05

    # 冷日多日序列不应被 0.63 截断打折
    rr_cold_single, _ = svc.calculate_rr(5.0)
    rr_cold_lag, bd_cold_lag = svc.calculate_rr(5.0, lag_temperatures=[5.0, 6.0, 7.0, 5.5, 4.0, 5.0, 6.0, 7.0])
    assert rr_cold_single > 1.0
    assert rr_cold_lag == pytest.approx(rr_cold_single, rel=1e-6)
    assert bd_cold_lag["lag_weighting_applied"] is False


@pytest.mark.parametrize("temp", [-2.0, 0.0, 10.0, 23.8, 30.0, 33.0])
def test_constant_temperature_invariant_profile_and_noncumulative(temp):
    """恒温输入不变量：连续相同温度的累积 RR 必须等于单日同温度基准 RR。"""
    profile_svc = DLNMRiskService(use_profile=True, profile_path=str(AR1_PROFILE_PATH))
    rr_base, _ = profile_svc.calculate_rr(temp)
    rr_const, _ = profile_svc.calculate_rr(temp, lag_temperatures=[temp] * 8)
    assert rr_const == pytest.approx(rr_base, rel=1e-9)

    noncum_svc = _make_noncumulative_service(mmt=22.0)
    rr_nc_base, _ = noncum_svc.calculate_rr(temp)
    rr_nc_const, bd_nc = noncum_svc.calculate_rr(temp, lag_temperatures=[temp] * 8)
    assert bd_nc["lag_weighting_applied"] is True
    assert bd_nc["lag_mode"] == "normalized_lag_weights"
    assert rr_nc_const == pytest.approx(rr_nc_base, rel=1e-6)


def test_noncumulative_lag_weights_strictly_normalized_and_zero_temp_preserved():
    """非累积模式中滞后权重之和必须严格等于 1.0，且 0.0°C 不会被当作缺失覆盖。"""
    svc = _make_noncumulative_service(mmt=22.0)
    assert sum(svc.lag_weights["heat"].values()) == pytest.approx(1.0, abs=1e-9)
    assert sum(svc.lag_weights["cold"].values()) == pytest.approx(1.0, abs=1e-9)

    rr_zero, bd_zero = svc.calculate_rr(0.0, lag_temperatures=[0.0, 0.0, None, 0.0])
    rr_twenty, _ = svc.calculate_rr(20.0)
    assert bd_zero["temperature"] == pytest.approx(0.0)
    assert bd_zero["lag_missing_days"] == 1
    assert bd_zero["lag_valid_days"] == 3
    assert rr_zero > rr_twenty


def test_profile_confidence_interval_and_boundary_mmt_flag(tmp_path):
    """解析并透传校准曲线 rr_low / rr_high 95%CI，并识别贴近搜索边界的 MMT。"""
    svc = DLNMRiskService(use_profile=True, profile_path=str(AR1_PROFILE_PATH))
    for t in (5.0, 23.8, 32.0):
        rr, bd = svc.calculate_rr(t, age=78, disease_type="cardiovascular")
        assert bd["rr_low"] is not None
        assert bd["rr_high"] is not None
        assert bd["rr_low"] <= bd["raw_dlnm_rr"] <= bd["rr_high"]
        assert bd["adjusted_rr_low"] <= rr <= bd["adjusted_rr_high"]

    boundary_profile = {
        "name": "boundary_test_profile",
        "version": "1.0",
        "mmt": 32.8,
        "max_lag": 7,
        "max_lag_cold": 14,
        "outcome_scope": "cases_60plus_dedup",
        "curve": [
            {"temp": float(t), "rr": 1.0 + 0.01 * abs(32.8 - t), "rr_low": 0.9, "rr_high": 1.4}
            for t in range(5, 34)
        ],
    }
    p = tmp_path / "boundary_profile.json"
    p.write_text(json.dumps(boundary_profile, ensure_ascii=False), encoding="utf-8")

    b_svc = DLNMRiskService(use_profile=True, profile_path=str(p))
    assert b_svc.mmt_boundary_flag is True
    assert b_svc.outcome_scope == "cases_60plus_dedup"
    assert b_svc.is_cases_60plus_aligned is True
    _, bd = b_svc.calculate_rr(30.0)
    assert bd["mmt_boundary_flag"] is True
    assert bd["is_cases_60plus_aligned"] is True


def test_local_training_uses_explicit_dedup_elderly_daily_visits():
    """仅用合成自然日汇总。零日必须有明确的零，构造服务时不读取明细表。"""
    base_day = date(2023, 1, 1)
    weather = pd.DataFrame([
        {'date': (base_day + timedelta(days=i)).isoformat(), 'tmean': 12 + i % 20}
        for i in range(-14, 45)
    ])
    visits = pd.DataFrame([
        {'date': (base_day + timedelta(days=i)).isoformat(), 'cases_60plus_dedup': int(i % 3 == 0)}
        for i in range(45)
    ])

    svc = DLNMRiskService.from_daily_aggregates(weather, visits, literature_weight=0.5)
    summary = svc.get_model_summary()

    assert svc.model_trained is True
    assert svc.curve_is_cumulative is False
    assert summary["outcome_scope"] == "cases_60plus_dedup"
    assert summary["baseline_outcome_scope"] == "cases_60plus_dedup"
    assert summary["is_cases_60plus_aligned"] is True
    assert not svc.elderly_daily_visits.empty
    # 45 天中保留全部明确标注的零值日。
    assert len(svc.elderly_daily_visits) == 45
    assert int(svc.elderly_daily_visits["visits"].max()) == 1
    assert int((svc.elderly_daily_visits["visits"] == 0).sum()) == 30

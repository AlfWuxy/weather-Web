# -*- coding: utf-8 -*-
"""P1 核心风险建模算法修复回归测试。"""
import ast
import math
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


# -------------------- DLNM --------------------


def test_dlnm_profile_stabilizes_cold_tail_and_normalizes_lags():
    from services.dlnm_risk_service import DLNMRiskService

    service = DLNMRiskService()
    assert service.profile_loaded is True
    assert service._cold_tail_stabilized is True
    assert set(service.disease_specific_rr) >= {'respiratory', 'cardiovascular', 'digestive'}
    assert math.isclose(sum(service.lag_weights['heat'].values()), 1.0, abs_tol=1e-9)
    assert math.isclose(sum(service.lag_weights['cold'].values()), 1.0, abs_tol=1e-9)

    rr_cold_extreme, br_extreme = service.calculate_rr(-3.0)
    rr_cold_mid, _ = service.calculate_rr(10.2)
    assert rr_cold_extreme >= rr_cold_mid - 1e-6
    assert br_extreme['cold_tail_stabilized'] is True

    # 常量滞后温度在 log-RR 空间加权后应严格保持基础 RR 不缩水。
    rr_single, _ = service.calculate_rr(30.0)
    rr_lag_const, _ = service.calculate_rr(30.0, lag_temperatures=[30.0] * 8)
    assert rr_lag_const == pytest.approx(rr_single, abs=1e-9)

    # 80 岁人群按实际冷/热暴露分别查询年龄易感修饰系数。
    _, br_cold_80 = service.calculate_rr(5.0, disease_type='cardiovascular', age=80)
    _, br_heat_80 = service.calculate_rr(33.0, disease_type='cardiovascular', age=80)
    assert br_cold_80['effect_type'] == 'cold'
    assert br_heat_80['effect_type'] == 'heat'
    assert br_cold_80['dlnm_age_modifier'] != br_heat_80['dlnm_age_modifier']

    # MMT 处超额风险为 0，叠加病种和年龄修饰后仍严格为 1.0。
    rr_mmt, br_mmt = service.calculate_rr(service.mmt, disease_type='cardiovascular', age=80)
    assert rr_mmt == pytest.approx(1.0, abs=1e-9)
    assert br_mmt['modification_mode'] == 'excess_risk'


# -------------------- 慢病专项风险 --------------------


def test_chronic_risk_elderly_mmt_not_saturated_and_vitals_monotonic():
    from services.chronic_risk_service import ChronicRiskService
    from services.dlnm_risk_service import get_dlnm_service

    mmt = get_dlnm_service().mmt
    service = ChronicRiskService()

    at_mmt = service.predict_individual_risk(
        {'age': 80, 'gender': '男', 'chronic_diseases': ['高血压']},
        {'temperature': mmt, 'aqi': None},
    )
    cvd = at_mmt['disease_risks']['cardiovascular']
    assert cvd['personal_rr'] == pytest.approx(1.0, abs=1e-6)
    assert at_mmt['overall_risk']['score'] < 100.0
    assert at_mmt['overall_risk']['score'] < 40.0

    # 加入升高生命体征后不得因口径切换而降低风险等级。
    order = {'低风险': 0, '中风险': 1, '高风险': 2}
    with_vitals = service.predict_individual_risk(
        {'age': 80, 'gender': '男', 'chronic_diseases': ['高血压'], 'vitals': {'sbp': 142}},
        {'temperature': mmt, 'aqi': None},
    )
    cvd_vitals = with_vitals['disease_risks']['cardiovascular']
    level_before = service._get_score_risk_level(cvd_vitals['risk_score_before_vitals'])
    assert order[cvd_vitals['risk_level']] >= order[level_before]
    assert cvd_vitals['risk_score'] >= cvd_vitals['risk_score_before_vitals']


def test_chronic_disease_inference_and_population_rep_age(monkeypatch):
    from services.chronic_risk_service import ChronicRiskService

    service = ChronicRiskService()
    assert 'respiratory' in service._infer_disease_types(['慢阻肺'])
    assert 'respiratory' in service._infer_disease_types(['COPD'])
    assert 'cardiovascular' in service._infer_disease_types(['脑卒中'])
    assert 'cardiovascular' in service._infer_disease_types(['糖尿病'])

    seen_ages = {}

    def fake_predict(user_info, weather_data, target_diseases=None):
        del weather_data
        key = target_diseases[0] if target_diseases else 'general'
        seen_ages.setdefault(key, []).append(user_info['age'])
        return {'overall_risk': {'score': 20.0, 'level': '低风险', 'rr': 1.1}}

    monkeypatch.setattr(service, 'predict_individual_risk', fake_predict)
    service.predict_population_risk({}, {'temperature': 30})
    assert 72 in seen_ages['respiratory']
    assert 72 in seen_ages['cardiovascular']
    assert all(age < 90 for ages in seen_ages.values() for age in ages)


# -------------------- 个人健康融合 --------------------


def test_personal_health_risk_mmt_orthogonal_paths_and_aqi_renormalization(app, db_session):
    from services.dlnm_risk_service import get_dlnm_service
    from services.health_risk_service import HealthRiskService

    mmt = get_dlnm_service().mmt
    service = HealthRiskService()

    res_no_aqi = service.assess_personal_weather_health_risk(
        {'age': 72, 'gender': '女', 'chronic_diseases': ['高血压'], 'community': ''},
        {'temperature': mmt, 'humidity': 60, 'data_source': 'QWeather', 'is_mock': False},
        {},
    )
    assert res_no_aqi['component_scores']['温度风险'] == 0.0
    assert res_no_aqi['community_context']['burden_available'] is False
    assert res_no_aqi['community_context']['cases_30d'] is None
    assert math.isclose(sum(p['weight'] for p in res_no_aqi['model_paths']), 1.0, abs_tol=1e-9)
    assert abs(
        sum(p['contribution'] for p in res_no_aqi['model_paths'])
        - res_no_aqi['fusion_breakdown']['final_score']
    ) <= 0.2

    res_with_aqi = service.assess_personal_weather_health_risk(
        {'age': 72, 'gender': '女', 'chronic_diseases': ['高血压'], 'community': ''},
        {'temperature': mmt, 'humidity': 60, 'aqi': 220, 'data_source': 'QWeather', 'is_mock': False},
        {},
    )
    assert res_with_aqi['model_paths'][0]['score'] > res_no_aqi['model_paths'][0]['score']
    assert res_with_aqi['model_paths'][1]['score'] > res_no_aqi['model_paths'][1]['score']

    # 高不确定性下必须先将 certainty 从 likely 降级为 possible，不得给出 immediate。
    caps = service._cap_semantics(score=88.0, high_probability=0.90, uncertainty_label='高')
    assert caps['certainty'] == 'possible'
    assert caps['urgency'] != 'immediate'


# -------------------- 社区风险与空间统计 --------------------


def test_community_gis_lookup_neutral_defaults_and_population_decoupling(db_session, monkeypatch):
    from core.db_models import Community, MedicalRecord
    from services.community_risk_service import CommunityRiskService

    db_session.add_all([
        Community(name='牛家垄周村', population=120, elderly_ratio=0.5, chronic_disease_ratio=0.2),
        Community(name='无坐标小村', population=100, elderly_ratio=0.4, chronic_disease_ratio=0.1),
        Community(name='无坐标大村', population=2000, elderly_ratio=0.4, chronic_disease_ratio=0.1),
    ])
    db_session.add(MedicalRecord(
        community='无坐标小村',
        visit_time=datetime(2026, 7, 19, 3),
        disease_category='合成病种',
    ))
    db_session.commit()

    service = CommunityRiskService()
    gis_profile = service.get_community_profile('牛家垄周村')
    assert gis_profile['spatial_source'] == 'gis_1km_grid'

    small = service.get_community_profile('无坐标小村')
    large = service.get_community_profile('无坐标大村')
    for prof in (small, large):
        assert prof['spatial_source'] == 'neutral_default'
        assert prof['green_space_ratio'] == 0.10
        assert prof['heat_island_index'] == 0.50
        assert prof['medical_accessibility'] == 0.60

    monkeypatch.setattr(
        'services.dlnm_risk_service.get_dlnm_service',
        lambda: SimpleNamespace(calculate_rr=lambda temperature: (1.8, {})),
    )
    score_small = service.calculate_community_risk_score('无坐标小村', weather_rr=1.8)
    score_large = service.calculate_community_risk_score('无坐标大村', weather_rr=1.8)
    assert score_small['normalized_score'] == score_large['normalized_score']
    assert score_large['expected_excess_visits'] > score_small['expected_excess_visits']

    # 全为中性空间字段时，SVI 权重自动归一至 sensitivity=1.0；高不确定性不再乘 0.93。
    neutral_map = service.generate_community_risk_map(
        {'temperature': 35},
        target_date=date(2026, 7, 19),
        window_days=30,
        disease_filter='合成病种',
        community_scope=['无坐标小村', '无坐标大村'],
    )
    for row in neutral_map['rankings']:
        assert row['svi_weights'] == {'sensitivity': 1.0, 'exposure': 0.0, 'adaptive_gap': 0.0}
        assert row['uncertainty_penalty'] == 1.0
        if row['uncertainty_index'] is not None and row['uncertainty_index'] >= 70:
            assert row['high_uncertainty_flag'] is True


def test_community_history_gamma_posterior_byar_and_fdr_suppression():
    from services.community_history import _benjamini_hochberg_q, _relative_risk

    _, ci_low, ci_high, p_small = _relative_risk(0, 1.0)
    _, _, _, p_large = _relative_risk(0, 5.0)
    assert ci_low == 0.0 and ci_high == pytest.approx(3.0)
    assert p_small == pytest.approx(min(0.5, math.exp(-1.0)))
    assert p_large == pytest.approx(min(0.5, math.exp(-5.0)))
    assert p_large < p_small

    # 多重检验中仅单个边缘 p=0.045 时，BH-FDR q 值不应误报为显著热点。
    p_vals = np.array([0.045] + [0.6] * 15)
    q_vals = _benjamini_hochberg_q(p_vals)
    assert q_vals[0] > 0.05


# -------------------- ML 预测与训练流水线 --------------------


def test_ml_feels_like_wind_units_zero_temp_and_normalization():
    from services.ml_prediction_service import MLPredictionService

    service = object.__new__(MLPredictionService)
    service.weather_defaults = {
        'tmean': 15.0,
        'tmin': 10.0,
        'tmax': 20.0,
        'feels_like': 14.0,
        'humidity': 70.0,
        'wind_speed': 2.5,
        'precipitation': 0.0,
        'sunshine_hours': 20000.0,
    }
    service.disease_weather_sensitivity = {
        '上呼吸道疾病': {'low_temp': 1.5, 'high_humidity': 1.2, 'low_humidity': 1.3},
    }

    # 静风（0.5 m/s = 1.8 km/h < 4.8 km/h）保持真实气温 0.0°C；有风时明显低于 0°C。
    assert service._calculate_feels_like(0.0, 60.0, 0.5) == 0.0
    assert service._calculate_feels_like(0.0, 60.0, 5.0) < 0.0

    # 合法 0.0°C 不被 or 20 吞没；QWeather km/h 风速自动除以 3.6 转为 m/s。
    scalars = service._extract_weather_scalars({
        'temperature': 0.0,
        'wind_speed': 18.0,
        'data_source': 'QWeather',
    })
    assert scalars['tmean'] == 0.0
    assert scalars['wind_speed'] == pytest.approx(5.0)

    class StubModel:
        def predict_proba(self, _x):
            return np.array([[0.7, 0.3]])

    class StubScaler:
        def transform(self, x):
            return x

    class StubEncoder:
        classes_ = np.array(['上呼吸道疾病', '痛风石'])

    service.model_loaded = True
    service.model = StubModel()
    service.scaler = StubScaler()
    service.label_encoder = StubEncoder()

    # 含天气特征的模型跳过二次倍率调整且概率之和为 1.0。
    service.model_info = {'feature_cols': ['age', 'tmean'], 'accuracy': 0.65}
    res_weather = service.predict_disease_risk(
        {'age': 70, 'gender': '男'},
        {'temperature': 0.0, 'humidity': 90, 'wind_speed': 1.0},
    )
    assert res_weather['success'] is True
    assert all(p['weather_multiplier'] == 1.0 for p in res_weather['predictions'])
    assert math.isclose(sum(p['probability'] for p in res_weather['predictions']), 1.0, abs_tol=1e-9)

    # 无天气特征的旧模型应用规则调整后仍归一化至 1.0。
    service.model_info = {'feature_cols': ['age'], 'accuracy': 0.65}
    res_legacy = service.predict_disease_risk(
        {'age': 70, 'gender': '男'},
        {'temperature': 0.0, 'humidity': 90, 'wind_speed': 1.0},
    )
    assert res_legacy['success'] is True
    assert math.isclose(sum(p['probability'] for p in res_legacy['predictions']), 1.0, abs_tol=1e-9)
    assert any(p['weather_multiplier'] != 1.0 for p in res_legacy['predictions'])


def test_ml_community_weights_and_gender_balance(monkeypatch):
    from services.ml_prediction_service import MLPredictionService

    service = object.__new__(MLPredictionService)
    service.model_loaded = True
    service.model_info = {}
    service.weather_defaults = {'tmean': 15.0, 'tmin': 10.0, 'tmax': 20.0, 'feels_like': 14.0, 'humidity': 70.0, 'wind_speed': 2.5, 'precipitation': 0.0, 'sunshine_hours': 20000.0}

    calls = []

    def fake_predict(user_info, _weather):
        calls.append((user_info['age'], user_info['gender']))
        score = 30.0 if user_info['gender'] == '男' else 10.0
        return {'success': True, 'risk_score': score, 'predictions': [], 'risk_factors': []}

    monkeypatch.setattr(service, 'predict_disease_risk', fake_predict)
    result = service.predict_community_risk({'name': '老龄社区', 'elderly_ratio': 0.5}, {})
    assert result['success'] is True
    # 若权重之和不为 1.0，男女平均后的恒定 20 分会偏离 20.0。
    assert result['risk_score'] == pytest.approx(20.0)
    assert sorted(calls) == sorted([(age, g) for age in (8, 25, 45, 65, 80) for g in ('男', '女')])


def test_ml_training_pipelines_use_chronological_split_without_leakage():
    for rel_path, require_ts_cv in (
        ('services/pipelines/train_multiclass_model.py', False),
        ('services/pipelines/train_optimized_model.py', True),
    ):
        source = (ROOT / rel_path).read_text(encoding='utf-8')
        tree = ast.parse(source)
        assert 'sort_values(\'就诊时间\')' in source
        assert 'chronological_80_20' in source
        imported_names = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        assert 'train_test_split' not in imported_names
        if require_ts_cv:
            assert 'TimeSeriesSplit' in imported_names
            assert 'StratifiedKFold' not in imported_names

# -*- coding: utf-8 -*-
"""慢病与 DLNM 双层修正透明度回归测试。"""

import pytest


def test_dlnm_breakdown_exposes_raw_and_internal_modifiers():
    from services.dlnm_risk_service import DLNMRiskService

    service = object.__new__(DLNMRiskService)
    service.model_trained = True
    service.mmt = 20.0
    service.disease_specific_rr = {
        'cardiovascular': {
            'heat_sensitivity': 1.2,
            'cold_sensitivity': 1.1,
            'age_modifier': lambda _age: 1.1,
        }
    }
    service.rr_cap_cumulative = 3.5
    service.literature_weight = 0.3
    service.literature_priors = {'age_modifiers': {}}
    service._get_base_rr = lambda _temperature: 1.25

    final_rr, breakdown = service.calculate_rr(32, disease_type='cardiovascular', age=70)

    assert final_rr == pytest.approx(1.25 * 1.2 * 1.1)
    assert breakdown['raw_dlnm_rr'] == pytest.approx(1.25)
    assert breakdown['dlnm_disease_modifier'] == pytest.approx(1.2)
    assert breakdown['dlnm_age_modifier'] == pytest.approx(1.1)
    assert breakdown['dlnm_adjusted_rr'] == pytest.approx(final_rr)
    assert breakdown['uncapped_final_rr'] == pytest.approx(final_rr)
    assert breakdown['rr_cap'] == pytest.approx(3.5)
    assert breakdown['rr_cap_applied'] is False


def test_dlnm_untrained_branch_keeps_uniform_breakdown():
    from services.dlnm_risk_service import DLNMRiskService

    service = object.__new__(DLNMRiskService)
    service.model_trained = False

    closed_rr, closed = service.calculate_rr(30)
    assert closed_rr is None
    assert closed['reason'] == 'model_unavailable'

    # 旧版简式只限显式研究对照，常规推断不得自动启用。
    final_rr, breakdown = service.calculate_reference_rr(30)
    assert breakdown['status'] == 'research_only'
    assert final_rr == pytest.approx(1.15)
    assert breakdown['calculation_branch'] == 'untrained_fallback'
    assert breakdown['raw_dlnm_rr'] == pytest.approx(final_rr)
    assert breakdown['dlnm_disease_modifier'] == pytest.approx(1.0)
    assert breakdown['dlnm_age_modifier'] == pytest.approx(1.0)
    assert breakdown['dlnm_adjusted_rr'] == pytest.approx(final_rr)


def test_dlnm_breakdown_marks_cap_without_changing_result():
    from services.dlnm_risk_service import DLNMRiskService

    service = object.__new__(DLNMRiskService)
    service.model_trained = True
    service.mmt = 20.0
    service.disease_specific_rr = {
        'cardiovascular': {
            'heat_sensitivity': 1.2,
            'cold_sensitivity': 1.1,
            'age_modifier': lambda _age: 1.1,
        }
    }
    service.rr_cap_cumulative = 3.5
    service.literature_weight = 0.3
    service.literature_priors = {'age_modifiers': {}}
    service._get_base_rr = lambda _temperature: 3.0

    final_rr, breakdown = service.calculate_rr(32, disease_type='cardiovascular', age=70)

    assert breakdown['uncapped_final_rr'] == pytest.approx(3.0 * 1.2 * 1.1)
    assert final_rr == pytest.approx(3.5)
    assert breakdown['dlnm_adjusted_rr'] == pytest.approx(3.5)
    assert breakdown['rr_cap_applied'] is True


def test_chronic_service_exposes_both_modifier_layers(monkeypatch):
    from services.chronic_risk_service import ChronicRiskService

    class FakeDLNMService:
        def calculate_rr(self, temperature, lag_temperatures=None, disease_type=None, age=None):
            del temperature, lag_temperatures, disease_type, age
            raw_rr = 1.2
            disease_modifier = 1.1
            age_modifier = 1.3
            adjusted_rr = raw_rr * disease_modifier * age_modifier
            return adjusted_rr, {
                'raw_dlnm_rr': raw_rr,
                'dlnm_disease_modifier': disease_modifier,
                'dlnm_age_modifier': age_modifier,
                'uncapped_final_rr': adjusted_rr,
                'dlnm_adjusted_rr': adjusted_rr,
                'rr_cap': 3.5,
                'rr_cap_applied': False,
                'calculation_branch': 'trained_model',
            }

    monkeypatch.setattr(
        'services.dlnm_risk_service.get_dlnm_service',
        lambda: FakeDLNMService(),
    )

    service = ChronicRiskService()
    result = service.predict_individual_risk(
        {'age': 45, 'gender': '男', 'chronic_diseases': ['高血压']},
        {'temperature': 32, 'humidity': 60, 'aqi': 50},
        target_diseases=['cardiovascular'],
    )
    risk = result['disease_risks']['cardiovascular']

    assert risk['raw_dlnm_rr'] == pytest.approx(1.2)
    assert risk['dlnm_disease_modifier'] == pytest.approx(1.1)
    assert risk['dlnm_age_modifier'] == pytest.approx(1.3)
    assert risk['dlnm_adjusted_rr'] == pytest.approx(1.716)
    assert risk['chronic_age_amplifier'] == pytest.approx(1.0)
    assert risk['comorbidity_amplifier'] == pytest.approx(1.0)
    assert risk['legacy_age_amplifier'] == pytest.approx(1.1)
    assert risk['double_counting_prevented'] is True
    assert risk['personal_rr'] == pytest.approx(1.716, abs=0.001)


def test_chronic_service_marginal_comorbidity_and_monotonic_vitals(monkeypatch):
    from services.chronic_risk_service import ChronicRiskService

    class FakeDLNMService:
        def calculate_rr(self, temperature, lag_temperatures=None, disease_type=None, age=None):
            del temperature, lag_temperatures, disease_type, age
            adjusted_rr = 1.2 * 1.1 * 1.3
            return adjusted_rr, {
                'raw_dlnm_rr': 1.2,
                'dlnm_disease_modifier': 1.1,
                'dlnm_age_modifier': 1.3,
                'uncapped_final_rr': adjusted_rr,
                'dlnm_adjusted_rr': adjusted_rr,
                'rr_cap': 3.5,
                'rr_cap_applied': False,
                'calculation_branch': 'trained_model',
            }

    monkeypatch.setattr(
        'services.dlnm_risk_service.get_dlnm_service',
        lambda: FakeDLNMService(),
    )

    service = ChronicRiskService()
    result = service.predict_individual_risk(
        {
            'age': 68,
            'gender': '男',
            'chronic_diseases': ['高血压', '糖尿病', '肾病'],
            'sbp': 165,
            'fbg': 8.2,
        },
        {'temperature': 32, 'humidity': 60, 'aqi': 50},
        target_diseases=['cardiovascular'],
    )
    risk = result['disease_risks']['cardiovascular']
    # 主病种已由 DLNM 计入，仅附加额外多重共病边际因子 1.16，且绝不再次乘算 age_amp
    assert risk['chronic_age_amplifier'] == pytest.approx(1.0)
    assert risk['comorbidity_amplifier'] == pytest.approx(1.16)
    assert risk['personal_rr'] == pytest.approx(1.716 * 1.16, abs=0.002)
    # personal_rr >= 1.5 -> 原为高风险；尽管 score 叠加 sbp/fbg 后仅 59.7 + 18 = 77.7 或低于 70 时，风险等级不得降级
    assert risk['risk_level'] == '高风险'
    assert result['overall_risk']['level'] == '高风险'

    # 专门验证 rr=1.51 -> pre_vital_score=45.3 (中风险区间)，提交 sbp=145 (+6 -> 51.3) 后仍保持高风险
    class EdgeHighRRService:
        def calculate_rr(self, temperature, lag_temperatures=None, disease_type=None, age=None):
            del temperature, lag_temperatures, disease_type, age
            return 1.52, {
                'raw_dlnm_rr': 1.52,
                'dlnm_disease_modifier': 1.0,
                'dlnm_age_modifier': 1.0,
                'uncapped_final_rr': 1.52,
                'dlnm_adjusted_rr': 1.52,
                'rr_cap': 3.5,
                'rr_cap_applied': False,
                'calculation_branch': 'trained_model',
            }

    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: EdgeHighRRService())
    edge_result = service.predict_individual_risk(
        {'age': 50, 'gender': '女', 'chronic_diseases': ['高血压'], 'sbp': 145},
        {'temperature': 32, 'humidity': 60},
        target_diseases=['cardiovascular'],
    )
    assert edge_result['disease_risks']['cardiovascular']['risk_score'] < 70
    assert edge_result['disease_risks']['cardiovascular']['risk_level'] == '高风险'
    assert edge_result['overall_risk']['level'] == '高风险'


def test_chronic_dictionary_alignment_copd_and_aqi_exclusion():
    from services.chronic_risk_service import ChronicRiskService

    service = ChronicRiskService()
    for disease in ('肾病', '糖尿病', '脑卒中'):
        assert 'cardiovascular' in service._infer_disease_types([disease])
    assert 'respiratory' in service._infer_disease_types(['慢阻肺'])

    # 缺 AQI 时剔除空气维度而不使用静默默认 50，且预报 AQI 不触发 high_aqi 规则
    missing_aqi = service.predict_individual_risk(
        {'age': 65, 'gender': '男', 'chronic_diseases': ['慢阻肺']},
        {'temperature': 24.5, 'humidity': 55},
        target_diseases=['respiratory'],
    )
    assert missing_aqi['air_quality_excluded'] is True
    assert missing_aqi['weather']['aqi'] is None
    assert missing_aqi['weather']['air_quality_available'] is False
    missing_rule_ids = {r['rule_id'] for r in missing_aqi['triggered_rules']}
    assert 'high_aqi' not in missing_rule_ids
    assert 'copd_heat_threshold' in missing_rule_ids

    forecast_aqi = service.predict_individual_risk(
        {'age': 65, 'gender': '男', 'chronic_diseases': ['慢阻肺']},
        {'temperature': 24.5, 'humidity': 55, 'aqi': 180, 'is_forecast': True},
        target_diseases=['respiratory'],
    )
    assert forecast_aqi['air_quality_excluded'] is True
    assert forecast_aqi['weather']['aqi'] is None
    forecast_rule_ids = {r['rule_id'] for r in forecast_aqi['triggered_rules']}
    assert 'high_aqi' not in forecast_rule_ids

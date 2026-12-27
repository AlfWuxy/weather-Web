"""慢病规则的执行次数、建议去重与解释证据。"""
from unittest.mock import Mock

import pytest

from services.chronic_risk_service import ChronicRiskService


@pytest.fixture
def service(monkeypatch):
    dlnm = Mock()
    dlnm.calculate_rr.return_value = (1.0, {})
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: dlnm)
    return ChronicRiskService()


@pytest.mark.parametrize(('predict', 'expected'), [
    (ChronicRiskService.predict_individual_risk, 1),
    (ChronicRiskService.predict_population_risk, 5),
])
def test_each_rule_runs_once_per_person_or_stratum(service, predict, expected):
    rules = service.recommendation_rules
    for rule in rules.values():
        rule['trigger'] = Mock(wraps=rule['trigger'])

    predict(service, {}, {'temperature': 32})

    assert {key: rule['trigger'].call_count for key, rule in rules.items()} == dict.fromkeys(rules, expected)


def test_recommendations_choose_by_priority_and_explain_keeps_all_matches(service):
    # 让先登记的高温规则与后登记、优先级更高的热浪规则同类。
    rules = service.recommendation_rules
    rules['heat_wave']['category'] = rules['heat_high_rr']['category']
    result = service.predict_individual_risk(
        {'age': 75, 'sbp': 161},
        {'temperature': 34, 'temperature_min': 23, 'aqi': 200, 'heat_wave_days': 3},
    )

    recommendations = result['recommendations']
    assert [r['rule_id'] for r in recommendations] == [
        'heat_wave', 'heat_night', 'aqi_high', 'elderly_extreme_weather', 'submitted_vitals',
    ]
    triggered = result['triggered_rules']
    assert [r['rule_id'] for r in triggered] == [
        'heat_wave', 'heat_high_rr', 'heat_night', 'aqi_high', 'elderly_extreme_weather',
    ]
    assert triggered[1] == {
        'rule_id': 'heat_high_rr', 'name': '高温风险升高',
        'thresholds': {'temperature': '>=32', 'rr': '>=1.3'},
        'params': {'temperature': 34.0, 'rr': 1.5}, 'triggered_at': triggered[0]['triggered_at'],
    }
    assert result['explain']['reasons'] == [
        '连续高温3天，累积风险增加', '气温偏高（34.0°C），风险升高', '预计夜间最低温度为 23.0°C',
    ]
    assert result['explain']['actions'] == [r['advice'] for r in recommendations]


def test_standalone_explain_accepts_external_actions_and_defaults(service):
    # ML 调用方独立传入上下文和自己的建议；调用者也可以省略建议。
    actions = [{'advice': text} for text in ('甲', '甲', '乙', '丙', '丁', '戊', '己')]
    explain, triggered = service.build_explain({'aqi': 150}, actions)
    assert [r['rule_id'] for r in triggered] == ['aqi_high']
    assert explain['actions'] == ['甲', '乙', '丙', '丁', '戊']

    defaults, triggered = service.build_explain({})
    assert defaults['reasons'] == triggered == []
    assert defaults['actions'] == [
        '注意补水，避免在高温或低温时段外出。',
        '按时服药，规律作息，保持室内通风。',
        '如有不适，请及时休息并观察。',
    ]

"""合成分类结果验证个人解读、预测返回结构及社区独立分档。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.ml_personal_risk import interpret_personal_risk
from services.ml_prediction_service import GENERIC_ERROR_MESSAGE, MLPredictionService


def _prediction(disease, probability):
    return {'disease': disease, 'probability': probability, 'percentage': f'{probability * 100:.1f}%'}


@pytest.mark.parametrize(('age', 'probabilities', 'weather', 'score', 'level', 'color'), [
    (18, [], None, 0, '低风险', 'success'),
    (60, [0.199], {'temperature': 39}, 39.965, '低风险', 'success'),
    (60, [0.2], {'temperature': 39}, 40, '中风险', 'warning'),
    (70, [0.399], {'temperature': 39, 'humidity': 91, 'aqi': 121}, 69.965, '中风险', 'warning'),
    (70, [0.4], {'temperature': 39, 'humidity': 91, 'aqi': 121}, 70, '高风险', 'danger'),
    (70, [0.95, 0.3, 0.2], {'temperature': 39, 'humidity': 91, 'aqi': 151, 'wind_speed': 12}, 100, '高风险', 'danger'),
])
def test_personal_score_boundaries(age, probabilities, weather, score, level, color):
    predictions = [_prediction('合成分类', value) for value in probabilities]
    result = interpret_personal_risk(age, predictions, weather)
    assert result['risk_score'] == pytest.approx(score)
    assert (result['risk_level'], result['risk_color']) == (level, color)


def test_ranked_probabilities_keep_thresholds_recommendation_order_and_cutoff():
    ranked = [_prediction(name, value) for name, value in (
        ('合成呼吸疾病', 0.5), ('合成胃病', 0.3), ('合成高血压', 0.15), ('第四项肺病', 0.15),
    )]
    result = interpret_personal_risk(65, ranked, {})
    assert result['risk_score'] == 35.5
    assert len(result['risk_factors']) == 1 and '65岁' in result['risk_factors'][0]
    assert result['weather_impact'] == {'level': '未知', 'description': '无天气数据'}
    assert [(r['category'], r['priority']) for r in result['recommendations']] == [
        ('老年健康', 'high'), ('呼吸系统', 'high'), ('消化系统', 'medium'),
        ('心血管系统', 'medium'), ('日常健康', 'low'),
    ]
    assert all('第四项' not in item['advice'] for item in result['recommendations'])
    ranked[0] = _prediction('合成呼吸疾病', 0.51)
    ranked[2] = _prediction('合成高血压', 0.16)
    changed = interpret_personal_risk(65, ranked, None)
    assert changed['risk_score'] == pytest.approx(45.85)
    assert '51.0%' in changed['risk_factors'][-1]


def test_weather_fields_preserve_each_existing_fallback():
    zero = interpret_personal_risk(40, [], {'temperature': 0})
    assert zero['risk_score'] == 0 and zero['risk_factors'] == []
    assert zero['weather_impact']['factors'] == ['温度适宜', '湿度适宜', '空气质量优']
    assert zero['recommendations'][0]['category'] == '低温防护'

    weather = {'temperature': 37, 'humidity': 92, 'aqi': 151, 'wind_speed': 11, 'feels_like': '坏值'}
    result = interpret_personal_risk(40, [], weather)
    assert result['risk_score'] == 38 and result['risk_factors'] == []
    assert result['weather_impact'] == {
        'level': '严重影响', 'color': 'danger', 'score': 8,
        'factors': ['极端温度', '湿度不适', '空气污染严重'], 'description': '极端温度、湿度不适、空气污染严重',
    }
    assert [item['category'] for item in result['recommendations']] == [
        '高温防护', '空气质量警告', '大风提醒', '高湿度提醒', '日常健康',
    ]


def test_real_prediction_wires_the_summary_to_explanations_and_preserves_failures(monkeypatch):
    monkeypatch.setattr(MLPredictionService, '_load_model', lambda self: None)
    service = MLPredictionService()
    service.model_loaded = True
    service.model = Mock()
    service.model.predict_proba.return_value = [[0.8, 0.2]]
    service.scaler = Mock()
    service.label_encoder = SimpleNamespace(classes_=['合成心血管分类', '合成消化分类'])
    explain = Mock(return_value=({'source': '合成规则'}, ['合成规则']))
    monkeypatch.setattr('services.chronic_risk_service.ChronicRiskService.build_explain', explain)
    weather = {'temperature': 37, 'humidity': 91, 'aqi': 116}
    result = service.predict_disease_risk({'age': 65, 'gender': '女'}, weather)
    assert result['success']
    assert list(result) == [
        'success', 'user_profile', 'predictions', 'top_prediction', 'risk_score', 'risk_level', 'risk_color',
        'risk_factors', 'weather_impact', 'recommendations', 'explain', 'rule_version', 'triggered_rules',
        'model_info', 'weather_conditions',
    ]
    assert (result['risk_score'], result['risk_level']) == (72, '高风险')
    context, actions = explain.call_args.args
    assert context['rr'] == pytest.approx(1 + 0.72 * 0.8)
    assert context['disease_type'] == 'cardiovascular' and actions == result['recommendations']
    assert result['explain'] == {'source': '合成规则'} and result['triggered_rules'] == ['合成规则']

    explain.side_effect = ValueError('合成规则不可用')
    no_explain = service.predict_disease_risk({'age': 65}, weather)
    assert no_explain['success'] and no_explain['explain'] is None and no_explain['triggered_rules'] == []
    assert no_explain['risk_score'] == result['risk_score']
    community = service.predict_community_risk({'name': '合成村', 'elderly_ratio': 0.2}, weather)
    assert 60 <= community['risk_score'] < 70 and community['risk_level'] == '高风险'
    assert all(isinstance(advice, str) for advice in community['recommendations'])
    assert service.predict_disease_risk({'age': 40}, {'temperature': 20, 'aqi': '坏值'}) == {
        'success': False, 'error': GENERIC_ERROR_MESSAGE, 'predictions': [],
    }

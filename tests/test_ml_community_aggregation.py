"""社区预测的失败状态和既有年龄组加权契约。"""
import pytest

from services.ml_prediction_service import GENERIC_ERROR_MESSAGE, MLPredictionService


@pytest.mark.parametrize('valid_ages,expected_score', [(set(), None), ({65}, 7.0), ({8, 25, 45, 65, 80}, 20.0)])
def test_community_prediction_requires_a_successful_group(monkeypatch, valid_ages, expected_score):
    service = MLPredictionService.__new__(MLPredictionService)
    service.model_loaded = True
    service.model_info = {}

    def predict(person, weather):
        if person['age'] not in valid_ages:
            return {'success': False, 'error': GENERIC_ERROR_MESSAGE}
        return {'success': True, 'risk_score': 20, 'predictions': [], 'risk_factors': []}

    monkeypatch.setattr(service, 'predict_disease_risk', predict)
    result = service.predict_community_risk({'name': '合成社区'}, {})
    if expected_score is None:
        assert result == {'success': False, 'error': GENERIC_ERROR_MESSAGE}
    else:
        assert result['success'] and result['risk_score'] == expected_score

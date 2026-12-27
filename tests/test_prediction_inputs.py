"""从两个机器学习预测入口核对计算服务实际收到的天气参数。"""
from datetime import date
from unittest.mock import Mock

import pytest


HEADERS = {'X-CSRF-Token': 'test-csrf-token'}
DEFAULT_WEATHER = {
    'temperature': 20, 'tmean': 20, 'tmin': 15, 'tmax': 25, 'feels_like': None,
    'humidity': 70, 'wind_speed': 2.5, 'precipitation': 0, 'aqi': 50, 'month': 7,
    'sunshine_hours': 20000.0, 'sunshine_duration_seconds': 20000.0,
}
EXPLICIT_WEATHER = {
    'temperature': 11, 'tmean': 12, 'tmin': 4, 'tmax': 19, 'feels_like': 7,
    'humidity': 81, 'wind_speed': 6.5, 'precipitation': 1.5, 'aqi': 37, 'month': 3,
}
MODEL_RESULT = {
    'success': True, 'explain': '合成测试', 'rule_version': 'v1', 'triggered_rules': [],
}


@pytest.fixture
def predictor(monkeypatch):
    model = Mock(spec=['predict_disease_risk', 'predict_community_risk'])
    model.predict_disease_risk.return_value = dict(MODEL_RESULT)
    model.predict_community_risk.return_value = dict(MODEL_RESULT)
    monkeypatch.setattr('services.ml_prediction_service.get_ml_service', lambda: model)
    return model


@pytest.mark.parametrize('submitted,expected', [
    pytest.param({}, DEFAULT_WEATHER, id='defaults'),
    pytest.param(
        {'temperature': -2.5, 'humidity': None, 'month': None,
         'sunshine_duration_seconds': None, 'sunshine_duration_hours': 1.5, 'sunshine_hours': 8},
        {**DEFAULT_WEATHER, 'temperature': -2.5, 'tmean': -2.5, 'tmin': -7.5, 'tmax': 2.5,
         'humidity': None, 'month': None, 'sunshine_hours': 5400.0, 'sunshine_duration_seconds': 5400.0},
        id='derived-temperatures-and-null-fields',
    ),
    pytest.param(
        {**EXPLICIT_WEATHER, 'sunshine_duration_seconds': 100, 'sunshine_duration_hours': 2,
         'sunshine_hours': 3},
        {**EXPLICIT_WEATHER, 'sunshine_hours': 100.0, 'sunshine_duration_seconds': 100.0},
        id='explicit-fields-and-seconds-precedence',
    ),
    pytest.param(
        {'sunshine_hours': 4},
        {**DEFAULT_WEATHER, 'sunshine_hours': 14400.0, 'sunshine_duration_seconds': 14400.0},
        id='legacy-hours',
    ),
])
def test_predictors_receive_weather(authenticated_client, app, monkeypatch, predictor, submitted, expected):
    monkeypatch.setattr('blueprints.api.prediction.now_local', lambda: date(2025, 7, 1))
    monkeypatch.setitem(app.config, 'FEATURE_EXPLAIN_OUTPUT', False)
    person = {'age': 72, 'gender': '女'}
    community = {'name': '合成社区', 'elderly_ratio': 0, 'chronic_disease_ratio': 0.14, 'population': 512}

    personal_result = authenticated_client.post(
        '/api/v1/ml/predict', json={**person, **submitted}, headers=HEADERS,
    )
    assert personal_result.status_code == 200
    assert personal_result.get_json() == {'success': True}
    predictor.predict_disease_risk.assert_called_once_with(person, expected)

    community_result = authenticated_client.post(
        '/api/v1/ml/predict-community', json={**community, **submitted}, headers=HEADERS,
    )
    assert community_result.status_code == 200
    assert community_result.get_json() == MODEL_RESULT
    predictor.predict_community_risk.assert_called_once_with(community, expected)


@pytest.mark.parametrize('submitted,error', [
    ({'sunshine_hours': 25}, '参数错误'),
    ({'sunshine_duration_hours': 25}, '参数错误'),
    ({'temperature': None, 'tmin': 0, 'tmax': 10}, '参数类型错误'),
])
def test_invalid_weather_stops_both_predictions(authenticated_client, app, monkeypatch, predictor, submitted, error):
    monkeypatch.setitem(app.config, 'DEBUG', False)
    for path in ('/api/v1/ml/predict', '/api/v1/ml/predict-community'):
        response = authenticated_client.post(path, json=submitted, headers=HEADERS)
        assert response.status_code == 400
        assert response.get_json() == {'success': False, 'error': error}
    predictor.predict_disease_risk.assert_not_called()
    predictor.predict_community_risk.assert_not_called()


def test_unknown_community_precedes_weather_validation(authenticated_client, predictor):
    response = authenticated_client.post(
        '/api/v1/ml/predict-community', json={'community_id': 999999, 'sunshine_hours': 25}, headers=HEADERS,
    )
    assert response.status_code == 200
    assert response.get_json() == {'success': False, 'error': '社区不存在'}
    predictor.predict_community_risk.assert_not_called()


def test_anonymous_predictions_require_login(client, predictor):
    with client.session_transaction() as session:
        session['_csrf_token'] = 'test-csrf-token'
    for path in ('/api/v1/ml/predict', '/api/v1/ml/predict-community'):
        response = client.post(path, json={}, headers=HEADERS)
        assert response.status_code == 302
        assert '/login?' in response.location
    predictor.predict_disease_risk.assert_not_called()
    predictor.predict_community_risk.assert_not_called()


@pytest.mark.parametrize(('payload', 'expected'), [
    (None, 321.0),
    ({}, 321.0),
    ({'sunshine_duration_seconds': '坏值', 'sunshine_hours': 3}, 321.0),
    ({'sunshine_duration_seconds': 0, 'sunshine_duration_hours': 3}, 0.0),
    ({'sunshine_duration_seconds': 99000, 'sunshine_hours': 30}, 86400.0),
    ({'sunshine_duration_hours': -1}, 0.0),
    ({'sunshine_duration_hours': 25, 'sunshine_hours': 3}, 86400.0),
    ({'sunshine_duration_hours': None, 'sunshine_hours': '1.5'}, 5400.0),
    ({'sunshine_hours': 24}, 86400.0),
    ({'sunshine_hours': 90125}, 321.0),
])
def test_direct_model_uses_its_own_sunshine_default_and_hour_limit(monkeypatch, caplog, payload, expected):
    from services.ml_prediction_service import MLPredictionService

    monkeypatch.setattr(MLPredictionService, '_load_model', lambda self: None)
    model = MLPredictionService()
    model.weather_defaults['sunshine_hours'] = 321.0
    assert model._normalize_sunshine_seconds(payload) == expected
    if payload == {'sunshine_hours': 90125}:
        assert 'sunshine_hours' in caplog.text and '90125' not in caplog.text
    else:
        assert 'sunshine_hours' not in caplog.text

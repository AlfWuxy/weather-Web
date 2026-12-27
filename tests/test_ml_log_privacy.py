"""预测失败时日志保留故障类别，公开状态只报告可用性与版本。"""
import json
from unittest.mock import Mock, mock_open

import pytest

from services import ml_prediction_service as ml


def _assert_diagnostic(caplog, level, operation):
    record, = [item for item in caplog.records if item.name == ml.__name__]
    assert record.levelname == level
    assert operation in record.getMessage() and 'ValueError' in record.getMessage()
    assert not (record.exc_info or record.exc_text or record.stack_info)
    assert 'SYNTHETIC_PRIVATE' not in caplog.text + repr(record.args)


def test_model_file_failure_is_private_in_both_status_routes(client, monkeypatch, caplog):
    monkeypatch.setattr(ml, '_is_sklearn_compatible', lambda *_: True)
    monkeypatch.setattr(ml.joblib, 'load', Mock(side_effect=ValueError('SYNTHETIC_PRIVATE/model.pkl')))
    service = ml.MLPredictionService()
    monkeypatch.setattr(ml, 'get_ml_service', lambda: service)
    for path in ('/api/ml/status', '/api/v1/ml/status'):
        response = client.get(path)
        assert response.status_code == 200
        payload = response.get_json()
        assert payload['success'] is True
        status = payload['status']
        assert status['model_loaded'] is status['loaded'] is False
        assert status['error'] and 'SYNTHETIC_PRIVATE' not in response.get_data(as_text=True)
        assert status['runtime_sklearn_version'] and status['expected_sklearn_version']
    _assert_diagnostic(caplog, 'WARNING', '模型加载失败')


@pytest.mark.parametrize('personal', [True, False])
def test_prediction_failures_keep_public_shape_without_logging_inputs(caplog, personal):
    model = ml.MLPredictionService.__new__(ml.MLPredictionService)
    model.model_loaded = True
    inputs = Mock()
    inputs.get.side_effect = ValueError('SYNTHETIC_PRIVATE 输入')
    expected = {'success': False, 'error': ml.GENERIC_ERROR_MESSAGE}
    if personal:
        result = model.predict_disease_risk(inputs, {})
        expected['predictions'] = []
    else:
        result = model.predict_community_risk(inputs, {})
    assert result == expected
    _assert_diagnostic(caplog, 'ERROR', '预测失败')


@pytest.mark.parametrize('config', [
    None, [], 'text', {'classes': None}, {'accuracy': 'not-a-number'},
    {'accuracy': 10**307}, {'accuracy': True}, {'f1_score': -0.1}, {'accuracy': float('nan')},
    {'classes': [{'private': 1}]}, {'feature_cols': [[]]}, {'weather_features': [1]},
    {'model_name': {}}, {'model_type': []}, {'description': ['SYNTHETIC_PRIVATE']},
    {'feature_importance': {'age': []}}, {'feature_importance': None},
])
def test_rejected_metadata_cannot_publish_a_partial_model(client, monkeypatch, caplog, config):
    if isinstance(config, dict):
        config = {'description': 'SYNTHETIC_PRIVATE', 'sklearn_compatible': True, **config}
    monkeypatch.setattr(ml, '_is_sklearn_compatible', lambda *_: True)
    monkeypatch.setattr(ml.joblib, 'load', Mock(return_value=object()))
    monkeypatch.setattr(ml, 'open', mock_open(read_data=json.dumps(config)), raising=False)
    service = ml.MLPredictionService()
    status = service.get_model_status()
    assert status['loaded'] is status['model_loaded'] is status['sklearn_compatible'] is False
    assert status['error'] and 'SYNTHETIC_PRIVATE' not in repr(status)
    assert service.model is service.label_encoder is service.scaler is None
    monkeypatch.setattr(ml, 'get_ml_service', lambda: service)
    for path in ('/api/ml/status', '/api/v1/ml/status'):
        response = client.get(path)
        assert response.status_code == 200
        assert response.get_json() == {'success': True, 'status': status}
    _assert_diagnostic(caplog, 'WARNING', '模型加载失败')


def test_compatible_legacy_metadata_and_version_mismatch(monkeypatch):
    metadata = {'model_name': '合成分类器', 'classes': ['甲', '乙'], 'accuracy': 0.75, 'feature_cols': ['age']}
    loader = Mock(side_effect=[object(), object(), object()])
    monkeypatch.setattr(ml.joblib, 'load', loader)
    monkeypatch.setattr(ml, 'open', mock_open(read_data=json.dumps(metadata)), raising=False)
    monkeypatch.setattr(ml, '_is_sklearn_compatible', lambda *_: True)
    status = ml.MLPredictionService().get_model_status()
    assert status['loaded'] is status['model_loaded'] is status['sklearn_compatible'] is True
    assert not status['error'] and all(status[key] == value for key, value in metadata.items())
    monkeypatch.setattr(ml, '_is_sklearn_compatible', lambda *_: False)
    status = ml.MLPredictionService().get_model_status()
    assert status['loaded'] is status['model_loaded'] is status['sklearn_compatible'] is False
    assert '版本不兼容' in status['error'] and status['runtime_sklearn_version']
    assert loader.call_count == 3

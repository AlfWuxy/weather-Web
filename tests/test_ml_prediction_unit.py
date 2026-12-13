"""历史就诊类别的合成回归。不读取、反序列化或拟合本地权重。"""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from config import DEFAULT_LOCATION
from core.status_content import FORBIDDEN_TERMS
from core.weather_evidence import point_hash
from services.ml_prediction_service import (
    CATEGORIES, FEATURES, ML_DISCLAIMER, ML_SERVICE_ROLE, MLPredictionService,
    ResidentMix, ReviewedVisitModel, VisitDay, get_ml_service, sunshine_seconds,
)


_DIGEST = point_hash(DEFAULT_LOCATION)
_NOW = datetime(2025, 4, 3, 1, tzinfo=timezone.utc)
_DAY = date(2025, 4, 2)
_PROFILE = {'age': 72, 'gender': '女'}
_VALUES = {
    'tmean': 0, 'tmin': 0, 'tmax': 0, 'feels_like': 0, 'humidity': 0,
    'wind_speed': 0, 'precipitation': 0, 'sunshine_duration_seconds': 0,
    'temperature_unit': '°C', 'humidity_unit': '%', 'wind_speed_unit': 'm/s', 'precipitation_unit': 'mm',
}


class _Identity:
    n_features_in_ = 15

    def transform(self, features):
        self.last = features.copy()
        return features


class _Model:
    n_features_in_ = 15
    classes_ = np.arange(13)
    calls = 0
    override = None

    def predict_proba(self, x):
        self.calls += len(x)
        if self.override is not None:
            return self.override
        result = np.zeros((len(x), 13))
        result[:, 0] = np.where(x[:, 0] >= 60, 0.8, 0.1)
        result[:, 1] = 1 - result[:, 0]
        return result[:, self.classes_]


def _mix(elderly_count=35):
    return ResidentMix(
        '参考社区', 'residents', _DAY, _NOW, 100,
        tuple(x for x in ((35, 0, 100 - elderly_count), (77, 1, elderly_count)) if x[2]), True,
    )


def _service(**kwargs):
    params = {
        'model': ReviewedVisitModel(
            _Model(), _Identity(), SimpleNamespace(classes_=CATEGORIES),
            FEATURES, ML_SERVICE_ROLE, date(2025, 4, 1), True,
        ),
        'day': VisitDay(_DAY, 0, _NOW, _DIGEST, 'Open-Meteo', dict(_VALUES), True),
        'expected_point': _DIGEST,
        'resident_reader': lambda *_: _mix(),
    }
    return MLPredictionService(**dict(params, **kwargs))


def _reject(result):
    assert not result['success']
    assert result['status'] == 'unavailable' and result['predictions'] == []
    assert result['service_role'] == ML_SERVICE_ROLE
    assert result['disclaimer'] == ML_DISCLAIMER
    assert 'risk_level' not in result and 'risk_score' not in result


def test_task_and_schema_match_the_published_category_list_without_incidence():
    cfg = json.loads((Path(__file__).resolve().parents[1] / 'models/feature_config.json').read_text('utf-8'))
    assert tuple(cfg['feature_cols']) == FEATURES
    assert tuple(cfg['classes']) == CATEGORIES
    assert set(cfg['weather_features']) == set(FEATURES[-8:])
    status = MLPredictionService().get_model_status()
    assert not status['model_loaded'] and not status['reference_available']
    assert 'accuracy' not in status and 'f1_score' not in status
    assert '不替代医师诊断' in status['disclaimer'] and '秒' in status['sunshine_unit_note']
    serialized = json.dumps(status, ensure_ascii=False)
    assert not any(term.lower() in serialized.lower() for term in FORBIDDEN_TERMS)
    _reject(MLPredictionService().predict_disease_risk(_PROFILE))
    _reject(MLPredictionService().predict_community_risk('参考社区'))


@pytest.mark.parametrize('weather', [
    None, {}, dict(_VALUES), {'temperature': 0}, {'humidity': 0}, {'temperature': float('nan')},
    {'is_mock': True}, {'is_demo': True},
])
def test_legacy_weather_is_never_an_archived_day(weather):
    service = _service(day=None)
    _reject(service.predict_disease_risk(_PROFILE, weather))
    _reject(service.predict_community_risk({'name': '参考社区', 'elderly_ratio': 0.3}, weather))
    assert service.model.predictor.calls == 0


@pytest.mark.parametrize('field', _VALUES)
def test_no_filling_missing_features_or_units(field):
    service = _service()
    service.day.values.pop(field)
    _reject(service.predict_disease_risk(_PROFILE))
    assert service.model.predictor.calls == 0


@pytest.mark.parametrize('age, code', [
    (0, 0), (17, 0), (18, 1), (39, 1), (40, 2), (59, 2),
    (60, 3), (79, 3), (80, 4), (120, 4),
])
def test_zero_temperature_wind_sunshine_and_midnight_remain_zero(age, code):
    service = _service()
    out = service.predict_disease_risk({'age': age, 'gender': '女'})
    assert out['success'] and out['reference_hour'] == 0
    assert out['reference_date'] == '2025-04-02'
    vec = service.model.scaler.last
    assert vec.shape == (1, 15)
    assert vec[0].tolist() == [age, 0, 4, 1, code, 2, 0] + [0] * 8
    assert not {'risk_score', 'risk_level', 'risk_factors', 'recommendations', 'accuracy', 'user_profile'} & set(out)
    assert not any('weather_multiplier' in row for row in out['predictions'])


@pytest.mark.parametrize('bad', [
    {'age': True}, {'age': 0.2}, {'age': 121}, {'age': -1}, {'age': 10**350},
    {'gender': ''}, {'gender': '未知'}, {'gender': []}, {'age': None}, {'other': 'unused'},
])
def test_missing_or_invalid_profile_never_becomes_40_or_male(bad):
    service = _service()
    _reject(service.predict_disease_risk(dict(_PROFILE, **bad)))
    _reject(service.predict_disease_risk({}))
    assert service.model.predictor.calls == 0


@pytest.mark.parametrize('bad', [
    {'tmean': None}, {'tmean': True}, {'tmin': 1}, {'tmax': -1}, {'feels_like': float('nan')},
    {'temperature': 0}, {'temperature_unit': 'F'}, {'wind_speed_unit': 'kt'}, {'humidity_unit': 1},
    {'wind_speed': -1}, {'precipitation': float('inf')}, {'sunshine_duration_seconds': 86401},
    {'sunshine_duration_hours': 1}, {'is_mock': True}, {'is_demo': True}, {'other': 'untrusted'},
])
def test_invalid_values_in_daily_input_reject_entire_distribution(bad):
    service = _service()
    service.day.values.update(bad)
    _reject(service.predict_disease_risk(_PROFILE))
    _reject(service.predict_community_risk('参考社区'))
    assert service.model.predictor.calls == 0


@pytest.mark.parametrize('bad', [
    {'verified': False}, {'source': 'placeholder'}, {'hour': False}, {'hour': 24},
    {'weather_point_hash': 'a' * 64}, {'day': date(2025, 4, 1)}, {'day': date(2025, 4, 3)},
    {'available_at': _NOW - timedelta(hours=10)}, {'available_at': _NOW.replace(tzinfo=None)},
    {'available_at': datetime(2099, 1, 1, tzinfo=timezone.utc)},
])
def test_turning_day_training_overlap_and_wrong_point_rejected(bad):
    service = _service()
    service.day = replace(service.day, **bad)
    _reject(service.predict_disease_risk(_PROFILE))
    assert not service.get_model_status()['reference_available']


def test_sunshine_units_and_wind_are_converted_only_once():
    assert sunshine_seconds({}) is None
    assert sunshine_seconds({'sunshine_duration_seconds': 0}) == 0
    assert sunshine_seconds({'sunshine_duration_hours': 5}) == 18000
    assert sunshine_seconds({'sunshine_duration_seconds': 18000, 'sunshine_duration_hours': 5}) == 18000
    assert sunshine_seconds({'sunshine_hours': 5}) is None
    with pytest.raises(ValueError):
        sunshine_seconds({'sunshine_hours': 18000}, allow_legacy=True)
    for raw in (True, -1, 25, float('nan'), 'unknown', 10**350):
        with pytest.raises(ValueError):
            sunshine_seconds({'sunshine_duration_hours': raw})
    service = _service()
    service.day.values.pop('sunshine_duration_seconds')
    service.day.values.update(wind_speed=18, wind_speed_unit='km/h', sunshine_duration_hours=5)
    assert service.predict_community_risk('参考社区')['success']
    inputs = service.model.scaler.last
    assert inputs[:, 12].tolist() == [5, 5]
    assert inputs[:, 14].tolist() == [18000, 18000]


@pytest.mark.parametrize('mode', ['classes', 'bool_class', 'labels', 'features', 'verified', 'role', 'scaler', 'predictor'])
def test_no_class_shifting_or_unreviewed_model(mode):
    service = _service()
    if mode == 'classes':
        service.model.predictor.classes_ = [0] * 13
    elif mode == 'bool_class':
        service.model.predictor.classes_ = [False, *range(1, 13)]
    elif mode == 'labels':
        service.model.label_encoder.classes_ = tuple(reversed(CATEGORIES))
    elif mode == 'features':
        service.model = replace(service.model, feature_names=tuple(reversed(FEATURES)))
    elif mode == 'verified':
        service.model = replace(service.model, verified=1)
    elif mode == 'role':
        service.model = replace(service.model, role='other')
    elif mode == 'scaler':
        service.model.scaler.n_features_in_ = 7
    else:
        service.model.predictor.feature_names_in_ = tuple(reversed(FEATURES))
    _reject(service.predict_disease_risk(_PROFILE))
    assert not service.get_model_status()['model_loaded']


def test_estimator_columns_resolved_by_class_not_position():
    service = _service()
    service.model.predictor.classes_ = np.arange(13)[::-1]
    result = service.predict_disease_risk(_PROFILE)
    assert result['predictions'][0] == {'disease': CATEGORIES[0], 'probability': 0.8}
    assert result['probability_sum'] == pytest.approx(1)
    service.day.values.update(tmean=39, tmin=32, tmax=44)
    assert service.predict_disease_risk(_PROFILE)['predictions'] == result['predictions']


@pytest.mark.parametrize('probabilities', [
    [[0] * 13], [[float('nan')] + [0] * 12], [[float('inf')] * 13], [[1.05, -0.05] + [0] * 11],
    [[0.4, 0.4] + [0] * 11], [[0.8, 0.4] + [0] * 11], [[1] + [0] * 11], [1] + [0] * 12,
    [[True] + [False] * 12], [[True] + [0.0] * 12], [[1, np.bool_(False)] + [0] * 11],
])
def test_bad_distribution_not_repaired_to_a_uniform_or_clipped_result(probabilities):
    service = _service()
    service.model.predictor.override = probabilities
    _reject(service.predict_disease_risk(_PROFILE))


@pytest.mark.parametrize('elderly_count', [0, 10, 35, 67, 90, 100])
def test_population_group_weights_reproduce_actual_shares_and_sum_to_one(elderly_count):
    service = _service(resident_reader=lambda *_: _mix(elderly_count))
    result = service.predict_community_risk('参考社区')
    weights = result['age_group_weights']
    assert weights['60–79岁'] + weights['80岁及以上'] == pytest.approx(elderly_count / 100)
    assert result['age_weight_sum'] == pytest.approx(1)
    assert math.fsum(weights.values()) == pytest.approx(1)
    assert result['probability_sum'] == pytest.approx(1)
    by_label = {p['disease']: p['probability'] for p in result['predictions']}
    assert by_label[CATEGORIES[0]] == pytest.approx(0.1 + 0.7 * elderly_count / 100)


@pytest.mark.parametrize('bad', [
    {'verified': False}, {'community': '其他'}, {'population': 98}, {'scope': 'visits'},
    {'as_of': date(2025, 4, 3)}, {'available_at': _NOW.replace(tzinfo=None)},
    {'strata': ()}, {'strata': ((39, 0, 40), (39, 0, 60))}, {'strata': ((75, True, 100),)},
    {'strata': ((75, 1, 0), (80, 1, 100))},
])
def test_unverified_or_incoherent_residents_do_not_get_default_weights(bad):
    service = _service(resident_reader=lambda *_: replace(_mix(), **bad))
    _reject(service.predict_community_risk('参考社区'))
    assert service.model.predictor.calls == 0


def test_one_bad_stratum_invalidates_the_whole_community():
    service = _service()
    service.model.predictor.override = [[1] + [0] * 12, [0] * 13]
    _reject(service.predict_community_risk('参考社区'))


def test_provider_revocation_and_no_cross_app_cache(app, monkeypatch):
    service = _service()
    with app.app_context():
        monkeypatch.setitem(app.config, 'QWEATHER_CANONICAL_LOCATION', DEFAULT_LOCATION)
        monkeypatch.setitem(app.extensions, 'visit_category_model', service.model)
        monkeypatch.setitem(app.extensions, 'visit_category_day', service.day)
        assert get_ml_service().predict_disease_risk(_PROFILE)['success']
        monkeypatch.delitem(app.extensions, 'visit_category_model')
        _reject(get_ml_service().predict_disease_risk(_PROFILE))
    _reject(get_ml_service().predict_disease_risk(_PROFILE))


@pytest.fixture
def _access(app, client, db_session, monkeypatch):
    from core.db_models import User
    from core.time_utils import today_local, utcnow

    service = _service()
    monkeypatch.setitem(app.config, 'QWEATHER_CANONICAL_LOCATION', DEFAULT_LOCATION)
    monkeypatch.setitem(app.extensions, 'visit_category_model', service.model)
    monkeypatch.setitem(app.extensions, 'visit_category_day', service.day)
    monkeypatch.setitem(app.extensions, 'visit_category_strata', service.reader)
    live = {
        'temperature': 0, 'wind_speed_unit': 'km/h', 'wind_speed': 18,
        'weather_point_hash': _DIGEST, 'is_mock': False, 'data_source': 'Open-Meteo',
        'observed_at': utcnow().isoformat(), 'temperature_range_source': 'daily',
        'temperature_range_updated_at': utcnow().isoformat(), 'temperature_estimated': False,
        'temperature_range_date': today_local().isoformat(), 'temperature_max': 37, 'temperature_min': -2,
    }

    def get_weather(location):
        assert location == '都昌县'
        return live, False

    monkeypatch.setattr('services.api_service.get_weather_with_cache', get_weather)
    monkeypatch.setattr('blueprints.tools.get_weather_with_cache', get_weather)
    account = User(username='qa_visit_reference', role='user', age=71, gender='女', community='参考社区')
    account.set_password('test-pass-2026')
    db_session.add(account)
    db_session.commit()
    token = 'test-visit-csrf'
    with client.session_transaction() as session:
        session['_user_id'] = account.get_id()
        session['_fresh'] = True
        session['_csrf_token'] = token
    return service, account, live, token


@pytest.mark.parametrize('prefix', ['/api/v1', '/api'])
def test_web_ml_ignores_client_weather_and_archive_replacements(client, _access, prefix):
    service, _, _, token = _access
    payload = {
        'age': 0, 'gender': '男', 'temperature': 42, 'month': 1, 'sunshine_duration_hours': 20,
        'day': '2099-01-01', 'hour': 14, 'weather': {'temperature': 39}, 'verified': True,
    }
    response = client.post(f'{prefix}/ml/predict', json=payload, headers={'X-CSRF-Token': token})
    assert response.status_code == 200
    data = response.get_json()
    assert data['success'] and data['reference_date'] == '2025-04-02' and data['reference_hour'] == 0
    assert data['service_role'] == ML_SERVICE_ROLE and '个人患病概率' in data['disclaimer']
    assert service.model.scaler.last[0].tolist() == [0, 1, 4, 1, 0, 2, 0] + [0] * 8
    assert data['weather_reference']['temperature'] == 0 and data['weather_reference']['wind_ms'] == 5
    notices = ' '.join(data['weather_reference']['notices'])
    assert '37°C' in notices and '0°C' in notices
    assert not {'risk_level', 'recommendations', 'age', 'gender'} & set(data)
    assert {tuple(sorted(item)) for item in data['predictions']} == {('disease', 'probability')}


def test_ui_if_archive_missing_keeps_weather_and_trip_without_profile(app, client, _access, monkeypatch):
    _, _, _, token = _access
    monkeypatch.delitem(app.extensions, 'visit_category_model')

    def no_profile():
        pytest.fail('无核验模型时不查询家庭资料')

    monkeypatch.setattr('blueprints.tools._tool_family_members', no_profile)
    text = client.post('/ml-prediction', data={'csrf_token': token, 'age': '82'}).get_data(as_text=True)
    assert '0°C' in text and '37°C' in text and '5.0 米/秒' in text
    assert '没有通过核验的分类模型' in text and '按乡镇查看去程和返程' in text
    assert '求助入口' in text and '13 类中的模型权重' not in text
    assert 'name="age"' not in text and 'name="member_id"' not in text
    response = client.post('/api/v1/ml/predict', json={'age': 72}, headers={'X-CSRF-Token': token})
    assert response.status_code == 200
    data = response.get_json()
    _reject(data)
    assert data['weather_reference']['temperature'] == 0


def test_ui_historical_day_independent_of_weather_failure(client, _access, monkeypatch):
    _, _, _, token = _access

    def down(_):
        raise RuntimeError('private exception details')

    monkeypatch.setattr('blueprints.tools.get_weather_with_cache', down)
    text = client.post('/ml-prediction', data={'age': '0', 'csrf_token': token}).get_data(as_text=True)
    assert '13 类中的模型权重' in text and '2025-04-02' in text
    assert '当前天气资料不足' in text and 'private exception details' not in text
    assert '个人患病概率' in text and 'value="0"' in text and '个人风险等级' not in text


@pytest.mark.parametrize('override', [
    {'weather_point_hash': 'f' * 64}, {'data_source': 'Unknown'}, {'is_mock': True}, {'is_demo': True},
    {'observed_at': '2000-02-01T18:00+08:00', 'temperature_range_date': '2000-02-01'},
])
def test_wrong_point_and_stale_current_weather_not_shown(client, _access, override):
    _, _, live, token = _access
    live.update(override)
    response = client.post('/api/ml/predict', json={}, headers={'X-CSRF-Token': token})
    assert response.status_code == 200
    data = response.get_json()
    assert data['success'] and data['weather_reference'] is None


def test_community_api_uses_authorized_source_not_untrusted_legacy_columns(client, db_session, _access):
    from core.db_models import Community

    service, account, _, token = _access
    comm = Community(name='参考社区', population=2, elderly_ratio=1.0)
    db_session.add(comm)
    db_session.commit()

    def post(**extra):
        return client.post('/api/v1/ml/predict-community', headers={'X-CSRF-Token': token},
                           json=dict(community_id=comm.id, **extra))

    # 与可编辑的居住区域同名也没有运营权限。
    assert post().status_code == 403
    assert service.model.predictor.calls == 0
    account.authorized_community = comm.name
    db_session.commit()
    response = post(name='其他村', elderly_ratio=0.99, population=650, gender='男')
    assert response.status_code == 200
    data = response.get_json()
    assert data['success']
    by_label = {p['disease']: p['probability'] for p in data['predictions']}
    assert by_label[CATEGORIES[0]] == pytest.approx(0.345)
    assert not {'name', 'community', 'population', 'age_group_weights', 'strata', 'resident_count'} & set(data)


@pytest.mark.parametrize('raw', [None, False, -1, 'NaN', 2**64, 1.85, '0', {'id': 1}])
def test_community_invalid_id_never_selects_default(client, _access, raw):
    service, _, _, token = _access
    response = client.post('/api/ml/predict-community', json={'community_id': raw},
                           headers={'X-CSRF-Token': token})
    assert response.status_code == 400 and not response.get_json()['success']
    assert service.model.predictor.calls == 0

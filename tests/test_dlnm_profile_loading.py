import json
from contextlib import redirect_stdout
from copy import deepcopy

import numpy as np
import pytest

from services.dlnm_risk_service import DLNMRiskService, get_dlnm_service


@pytest.fixture
def trained_service(tmp_path, monkeypatch):
    def train(service):
        service.temperature_rr = {15.0: 1.15, 25.0: 1.05}
        service.mmt = 22.0
        service.lag_weights = {'heat': {0: 0.6, 1: 0.4}, 'cold': {0: 1.0}}
        service.model_trained = True

    monkeypatch.setattr(DLNMRiskService, '_load_weather_data', lambda self: None)
    monkeypatch.setattr(DLNMRiskService, '_load_medical_data', lambda self: None)
    monkeypatch.setattr(DLNMRiskService, '_train_model', train)
    return DLNMRiskService(use_profile=False, profile_path=tmp_path / 'synthetic.json')


def write_profile(service, **changes):
    profile = {
        'curve': [
            {'temp': 30, 'rr': 1.8}, {'temp': '缺测', 'rr': 1.7},
            {'temp': 20, 'rr': 1.0}, {'temp': 20, 'rr': 1.0},
            {'temp': '10.004', 'rr': '-0.5'}, {'temp': 5, 'rr': None},
        ],
        'mmt': '20.5',
        'max_lag': 1,
        'max_lag_cold': 2,
        'rr_caps': {'single_day': 1.5, 'cumulative': 1.9},
        'lag_weights': {'heat': [0.7, 0.3], 'cold': [0.2, 0.3, 0.5]},
        'name': '合成校准',
        'metrics': {'sample_size': 8},
    }
    service.profile_path.write_text(json.dumps({**profile, **changes}), encoding='utf-8')


@pytest.mark.parametrize('invalid', [
    {'mmt': None},
    {'max_lag': '无效'},
    {'max_lag_cold': '无效'},
    {'rr_caps': {'single_day': '无效'}},
    {'rr_caps': {'single_day': 1.5, 'cumulative': '无效'}},
    {'lag_weights': {'heat': [0.7, '无效']}},
    {'lag_weights': {'heat': [0.7, 0.3], 'cold': [0.2, '无效']}},
], ids=['mmt', 'max-lag', 'max-lag-cold', 'single-cap', 'cumulative-cap', 'heat', 'cold-after-heat'])
def test_rejected_profile_preserves_trained_model(trained_service, invalid, capsys):
    service = trained_service
    before = deepcopy(vars(service))
    prediction = service.calculate_rr(25, lag_temperatures=[25, 15])
    write_profile(service, **invalid)

    assert service._load_calibrated_profile() is False
    assert '加载外部校准模型失败' in capsys.readouterr().out
    np.testing.assert_equal(vars(service), before)
    assert service.calculate_rr(25, lag_temperatures=[25, 15]) == prediction


def test_singleton_uses_trained_model_after_rejected_profile(trained_service, monkeypatch):
    write_profile(trained_service, lag_weights={'heat': [0.7, 0.3], 'cold': ['无效']})
    monkeypatch.setenv('DLNM_PROFILE_PATH', str(trained_service.profile_path))
    monkeypatch.setenv('DLNM_USE_PROFILE', '1')
    monkeypatch.setattr('services.dlnm_risk_service._dlnm_service', None)

    cached = get_dlnm_service()
    assert get_dlnm_service() is cached
    assert cached.get_model_summary() == trained_service.get_model_summary()
    assert cached.calculate_rr(25, [25, 15]) == trained_service.calculate_rr(25, [25, 15])


def test_unprintable_profile_name_preserves_trained_model(trained_service, tmp_path):
    before = deepcopy(vars(trained_service))
    write_profile(trained_service, name='损坏的名称\ud800')
    log_path = tmp_path / 'calibration.log'
    with log_path.open('w', encoding='utf-8') as log, redirect_stdout(log):
        loaded = trained_service._load_calibrated_profile()

    assert loaded is False
    assert '加载外部校准模型失败' in log_path.read_text(encoding='utf-8')
    np.testing.assert_equal(vars(trained_service), before)


def test_failed_reload_keeps_working_profile_until_next_success(trained_service):
    service = trained_service
    service.profile_path.write_text(json.dumps({
        'curve': [{'temp': 10, 'rr': 1.2}, {'temp': 28, 'rr': 1.4}],
    }), encoding='utf-8')
    assert service._load_calibrated_profile() is True
    assert service.profile_name == 'synthetic'
    assert service.percentiles['p50'] == pytest.approx(19)
    assert service.lag_weights == {'heat': {0: 0.6, 1: 0.4}, 'cold': {0: 1.0}}
    before = deepcopy(vars(service))
    prediction = service.calculate_rr(25)

    write_profile(service, lag_weights={'heat': [0.7, 0.3], 'cold': ['无效']})
    assert service._load_calibrated_profile() is False
    np.testing.assert_equal(vars(service), before)
    assert service.calculate_rr(25) == prediction

    write_profile(service)
    assert service._load_calibrated_profile() is True
    assert service.profile_loaded and service.model_trained
    assert service.model_source == 'calibrated_profile'
    assert service.profile_name == '合成校准'
    assert service.model_profile_metrics == {'sample_size': 8}
    assert (service.mmt, service.max_lag, service.max_lag_cold) == (20.5, 1, 2)
    assert (service.rr_cap_single, service.rr_cap_cumulative) == (1.5, 1.9)
    assert service.percentiles == before['percentiles']
    assert service.lag_weights == {'heat': {0: 0.7, 1: 0.3}, 'cold': {0: 0.2, 1: 0.3, 2: 0.5}}
    assert service.temperature_rr == {10.0: 0.01, 20.0: 1.0, 30.0: 1.8}
    np.testing.assert_array_equal(service._profile_temp_grid, [10.004, 20.0, 30.0])
    np.testing.assert_array_equal(service._profile_rr_grid, [-0.5, 1.0, 1.8])
    assert service.calculate_rr(5)[0] == pytest.approx(0.01)
    assert service.calculate_rr(25)[0] == pytest.approx(1.4)
    assert service.calculate_rr(35)[0] == pytest.approx(1.5)


@pytest.mark.parametrize('invalid', [
    {'rr_caps': {'cumulative': -1}}, {'rr_caps': {'single_day': 0}},
    {'rr_caps': {'single_day': 'inf'}}, {'mmt': 'NaN'},
    {'lag_weights': {'cold': ['NaN']}}, {'lag_weights': {'heat': ['-inf']}},
    {'curve': [{'temp': 'inf', 'rr': 1.1}]}, {'curve': [{'temp': 20, 'rr': 'inf'}]},
])
def test_invalid_numeric_profile_cannot_publish_nonfinite_or_negative_risk(trained_service, invalid):
    before = deepcopy(vars(trained_service))
    write_profile(trained_service, **invalid)
    assert not trained_service._load_calibrated_profile()
    np.testing.assert_equal(vars(trained_service), before)

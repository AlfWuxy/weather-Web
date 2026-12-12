# -*- coding: utf-8 -*-
"""Forecast service regression tests."""

import math
from datetime import date

import pytest


def test_normalize_forecast_entry_preserves_zero_p50():
    from services.forecast_service import ForecastService

    service = ForecastService()
    normalized = service._normalize_forecast_entry({
        'temperature_ensemble_p50': 0,
        'temperature_ensemble_mean': 5,
        'temperature': 8,
    })

    assert normalized['temperature_p50'] == 0.0
    assert normalized['temp'] == 0.0


def test_composite_exposure_returns_score_stages_and_input_trace():
    from services.forecast_service import ForecastService

    service = ForecastService.__new__(ForecastService)
    result = service._composite_exposure_risk(
        temperature=36,
        temp_min=None,
        humidity=None,
        pm25=None,
        aqi=100,
        temp_min_fallback=26,
    )

    assert result['synergy_bonus'] == 12.0
    assert result['pre_clip_score'] == 63.4
    assert result['final_score'] == 63.4
    assert result['score'] == result['final_score']
    assert result['pm25_source'] == 'aqi_proxy'
    assert result['inputs']['pm25'] == {
        'used_value': 65.0,
        'imputed': True,
        'source': 'aqi_proxy',
        'detail_source': 'day_aqi_input',
        'aqi_used': 100.0,
        'aqi_imputed': False,
    }
    assert result['inputs']['humidity']['used_value'] == 60.0
    assert result['inputs']['humidity']['imputed'] is True
    assert result['inputs']['temp_min'] == {
        'used_value': 26.0,
        'imputed': True,
        'source': 'temperature_uncertainty_lower',
    }

    reused_observation_result = service._composite_exposure_risk(
        temperature=32,
        temp_min=24,
        humidity=80,
        pm25=42,
        aqi=120,
        pm25_origin='current_weather_context',
    )
    assert reused_observation_result['pm25_source'] == 'current_observation_reuse'
    assert reused_observation_result['inputs']['pm25']['used_value'] == 42.0
    assert reused_observation_result['inputs']['pm25']['imputed'] is True
    assert reused_observation_result['inputs']['pm25']['source'] == 'current_observation_reuse'
    assert reused_observation_result['inputs']['pm25']['detail_source'] == 'current_weather_context'

    current_aqi_result = service._composite_exposure_risk(
        temperature=32,
        temp_min=24,
        humidity=80,
        pm25=None,
        aqi=80,
        aqi_origin='current_weather_context',
    )
    assert current_aqi_result['pm25_source'] == 'current_observation_aqi_proxy'
    assert current_aqi_result['inputs']['pm25']['detail_source'] == 'current_weather_context'
    assert current_aqi_result['inputs']['pm25']['aqi_used'] == 80.0

    default_aqi_result = service._composite_exposure_risk(
        temperature=32,
        temp_min=24,
        humidity=80,
    )
    assert default_aqi_result['pm25_source'] == 'default_aqi_50'
    assert default_aqi_result['inputs']['pm25']['source'] == 'default_aqi_50'
    assert default_aqi_result['inputs']['pm25']['aqi_used'] == 50.0
    assert default_aqi_result['inputs']['pm25']['aqi_imputed'] is True


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('temperature_max', None),
        ('temperature_min', float('nan')),
        ('temperature_mean', float('inf')),
        ('humidity', 'invalid'),
    ],
)
def test_qweather_forecast_contract_rejects_missing_or_nonfinite_fields(field, value):
    from core.weather import _valid_qweather_only_forecast

    day = {
        'date': '2026-07-10',
        'temperature_max': 32,
        'temperature_min': 24,
        'temperature_mean': 28,
        'humidity': 70,
        'data_source': 'QWeather',
        'is_mock': False,
    }
    day[field] = value

    assert _valid_qweather_only_forecast([day], days=1) is False


def test_qweather_normalizer_does_not_insert_temperature_or_humidity_defaults():
    from services.weather_service import WeatherService

    service = WeatherService.__new__(WeatherService)
    normalized = service._normalize_qweather_daily_entry({
        'fxDate': '2026-07-10',
        'tempMax': 'nan',
        'tempMin': None,
        'humidity': 'inf',
    })

    assert normalized['temperature_max'] is None
    assert normalized['temperature_min'] is None
    assert normalized['temperature_mean'] is None
    assert normalized['humidity'] is None


def test_predict_daily_visits_exposes_raw_probability_inputs(monkeypatch):
    from services.forecast_service import ForecastService

    class FakeDlnmService:
        seasonal_baseline = {}

        def calculate_rr(self, temperature, lag_temps=None):
            return 2.0, {'temperature': temperature, 'lag_temps': lag_temps}

    monkeypatch.setattr(
        'services.dlnm_risk_service.get_dlnm_service',
        lambda: FakeDlnmService(),
    )

    service = ForecastService.__new__(ForecastService)
    service.visit_mean = 50.0
    service.visit_threshold_p90 = 30.0
    service.max_observed_daily_visits = 20.0

    result = service.predict_daily_visits(temperature=35, lag_temps=[35], dow=6)

    expected_std = math.sqrt(70.0 + 70.0 ** 2 / 2.0)
    assert result['raw_point_estimate'] == 70.0
    assert result['point_estimate'] == 40.0
    assert result['rr'] == 2.0
    assert result['baseline'] == 50.0
    assert result['dow_factor'] == 0.7
    assert result['visit_threshold_p90'] == 30.0
    assert result['std_estimate'] == pytest.approx(expected_std, abs=1e-4)
    assert result['probability_method'] == 'normal_approximation'
    assert result['guardrail_cap'] == 40.0
    assert result['guardrail_applied'] is True


def test_predictability_reports_external_and_derived_branches():
    from services.forecast_service import ForecastService

    service = ForecastService.__new__(ForecastService)
    external = service._calculate_predictability(
        lead_day=4,
        model_spread=2.0,
        model_count=3,
        external_score=87,
    )
    derived = service._calculate_predictability(
        lead_day=3,
        model_spread=1.5,
        model_count=3,
    )

    assert external['branch'] == 'external'
    assert external['score'] == 87.0
    assert external['inputs']['external_score'] == 87.0
    assert external['inputs']['lead_penalty'] is None
    assert external['inputs']['model_bonus'] is None

    assert derived['branch'] == 'derived'
    assert derived['raw_score'] == 74.0
    assert derived['score'] == 74.0
    assert derived['inputs']['lead_penalty'] == 6.0
    assert derived['inputs']['model_bonus'] == 4.0


def test_forecast_cards_do_not_substitute_visit_probability_for_composite_score():
    from services.forecast_cards import build_forecast_cards

    qweather_days = [{
        'date': '2026-07-10',
        'temperature_max': 31,
        'temperature_min': 24,
        'temperature_mean': 27.5,
        'humidity': 70,
        'condition': '多云',
        'data_source': 'QWeather',
        'is_mock': False,
    }]
    health_forecasts = [{
        'date': '2026-07-10',
        'probability_high_visits': 82.0,
        'composite_exposure': {},
    }]

    card = build_forecast_cards(qweather_days, health_forecasts, date(2026, 7, 10))[0]

    assert card['probability_high_visits'] == 82.0
    assert card['risk_available'] is False
    assert card['risk_score'] is None
    assert card['risk_level'] == 'unknown'


def test_forecast_cards_pass_transparency_inputs():
    from services.forecast_cards import build_forecast_cards

    qweather_days = [{
        'date': '2026-07-10',
        'temperature_max': 33,
        'temperature_min': 25,
        'temperature_mean': 29,
        'humidity': 72,
        'condition': '晴',
        'data_source': 'QWeather',
        'is_mock': False,
    }]
    health_forecasts = [{
        'date': '2026-07-10',
        'probability_high_visits': 63.2,
        'composite_exposure': {
            'score': 71.2,
            'pre_clip_score': 104.7,
            'final_score': 100.0,
            'synergy_bonus': 18.0,
            'pm25_source': 'aqi_proxy',
            'components': {'heat': 80, 'pm25': 55, 'humidity': 44, 'hot_night': 100},
            'inputs': {
                'temperature': {'used_value': 34.0, 'imputed': False, 'source': 'corrected_forecast'},
                'temp_min': {'used_value': 25.0, 'imputed': True, 'source': 'temperature_uncertainty_lower'},
                'humidity': {'used_value': 60.0, 'imputed': True, 'source': 'default_60'},
                'pm25': {
                    'used_value': 52.0,
                    'imputed': True,
                    'source': 'aqi_proxy',
                    'detail_source': 'day_aqi_input',
                    'aqi_used': 80.0,
                },
            },
        },
        'visits': {
            'point_estimate': 40.0,
            'raw_point_estimate': 47.25,
            'rr': 1.35,
            'baseline': 35.0,
            'dow_factor': 1.0,
            'visit_threshold_p90': 42.0,
            'std_estimate': 18.4,
            'probability_method': 'normal_approximation',
            'guardrail_cap': 40.0,
            'guardrail_applied': True,
        },
        'predictability': {
            'score': 76.0,
            'label': '高',
            'branch': 'derived',
            'raw_score': 76.0,
            'inputs': {
                'external_score': None,
                'lead_day': 2,
                'model_spread': 1.2,
                'model_count': 2,
                'lead_penalty': 3.0,
                'model_bonus': 2.0,
            },
        },
    }]

    card = build_forecast_cards(qweather_days, health_forecasts, date(2026, 7, 10))[0]

    assert card['risk_score'] == 100
    assert card['composite_pre_clip_score'] == 104.7
    assert card['composite_synergy_bonus'] == 18.0
    assert card['pm25_source'] == 'aqi_proxy'
    assert card['pm25_used'] == 52.0
    assert card['humidity_imputed'] is True
    assert card['temp_min_imputed'] is True
    assert card['visit_raw_point_estimate'] == 47.25
    assert card['visit_threshold_p90'] == 42.0
    assert card['visit_dow_factor'] == 1.0
    assert card['predictability_branch'] == 'derived'
    assert card['predictability_lead_penalty'] == 3.0
    assert card['predictability_model_bonus'] == 2.0


def test_forecast_page_excludes_imputed_scores_and_visit_probabilities(authenticated_client, monkeypatch):
    from forecast_week_cases import no_clinical_model, weather_week

    rows, cached, meta = weather_week()
    # 旧缓存或其他调用方夹带了概率、空气代理和负荷统计，不能借气温核实一并展示。
    for idx, row in enumerate(rows):
        row.update(
            probability_high_visits=61.5,
            composite_exposure={
                'score': 72.0,
                'pm25_source': 'current_observation_reuse' if idx == 0 else 'aqi_proxy',
                'inputs': {'pm25': {'used_value': 52.0, 'imputed': True}},
            },
            visits={'raw_point_estimate': 39.5, 'visit_threshold_p90': 38.0},
            predictability={'score': 88.0, 'branch': 'external'},
        )
    monkeypatch.setattr('blueprints.tools.get_qweather_forecast_with_cache',
                        lambda location, days=7: (rows, cached, meta))
    monkeypatch.setattr('services.forecast_service.get_forecast_service', no_clinical_model)
    response = authenticated_client.get('/forecast-7day')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '26° / 18°' in body and '暂不显示健康评分' in body
    assert '最高气温' in body and '最低气温' in body
    assert all(item not in body for item in (
        'data-metric-info="forecast_exposure_score"', 'data-metric-info="forecast_visit_probability"',
        'data-metric-info="forecast_predictability"',
        '61.5%', '风险 72', '补水 1.5L', '当前实况复用', '默认AQI', '本周暂无高风险日',
    ))


@pytest.mark.parametrize('change', [
    {'is_mock': True}, {'is_demo': True}, {'is_stale': True}, {'data_source': 'Other'},
    {'source': 'Other'}, {'location': '异地'}, {'location_code': '120,30'},
    {'date': '2026-02-30'}, {'forecast_date': '2026-02-30'}, {'update_time': '2026-06-01 00:00'},
    {'temperature_max': True}, {'temperature_min': 'NaN'}, {'temperature_mean': float('inf')},
    {'temperature_min': 25}, {'temperature_mean': 20}, {'humidity': -1}, {'humidity': '1e2'}, {'temperature_estimated': True},
    {'stale': True}, {'fxDate': '2026-02-30'}, {'temperature_unit': 'F'}, {'unit': 'i'},
    {'tempMax': 32}, {'tempMin': '1'}, {'fetched_at_utc': None}, {'updateTime': 'bad'},
    {'expires_at': '2021-01-01T00:00Z'}, {'receipt': None}, {'cache_valid_until_utc': '2030-12-31T12:00Z'},
])
def test_verified_week_rejects_conflicting_daily_entry(app, change):
    from core.time_utils import today_local
    from forecast_week_cases import weather_week
    from services.forecast_cards import verified_weather_week

    with app.app_context():
        days, _, meta = weather_week()
        days[0].update(change)
        assert verified_weather_week(days, meta, today_local()) == []


@pytest.mark.parametrize('change', [
    {'location_code': '120,30'}, {'location': '外地'}, {'is_mock': True}, {'error': 'invalid'},
    {'data_source': 'Other'}, {'cache_fetched_at_utc': '2026-05-01T01:01:01Z'},
    {'cache_valid_until_utc': '2030-01-01T01:01:01Z'}, {'success': False},
])
def test_verified_week_rejects_wrong_site_or_incomplete_batch(app, change):
    from core.time_utils import today_local
    from forecast_week_cases import weather_week
    from services.forecast_cards import verified_weather_week

    with app.app_context():
        days, _, meta = weather_week()
        meta.update(change)
        assert verified_weather_week(days, meta, today_local()) == []


def test_verified_week_checks_clocks_and_keeps_independent_signals(app, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from forecast_week_cases import weather_week
    from services import forecast_cards

    with app.app_context():
        days, _, meta = weather_week()
        now = datetime(2026, 8, 13, 6, tzinfo=timezone.utc)
        monkeypatch.setattr(forecast_cards, 'utcnow', lambda: now)
        start = now.date()
        for offset, row in enumerate(days):
            row['date'] = row['forecast_date'] = (start + timedelta(days=offset)).isoformat()

        def checked(delta, cache=None):
            meta['update_time'] = (now - delta).isoformat()
            for item in days:
                item['update_time'] = meta['update_time']
            return forecast_cards.verified_weather_week(days, dict(meta, **(cache or {})), start)

        assert not checked(timedelta(minutes=-1))
        assert not checked(timedelta(hours=12))
        assert not checked(timedelta(hours=15))
        fresh = timedelta(hours=2)
        receipts = {'cache_fetched_at_utc': (now - timedelta(minutes=5)).isoformat(),
                    'cache_valid_until_utc': (now + timedelta(minutes=15)).isoformat()}
        cards = checked(fresh, receipts)
        assert len(cards) == 7
        assert cards[2]['cold'] and cards[2]['heat']
        assert cards[5]['heat'] is False and cards[5]['temp_high'] == 34.99
        assert cards[3]['temp_low'] == 0
        assert not checked(fresh, dict(receipts, cache_valid_until_utc=now.isoformat()))
        assert not checked(timedelta(minutes=1), receipts)
        assert not checked(fresh, dict(receipts, cache_fetched_at_utc=(now + timedelta(seconds=1)).isoformat()))
        assert not checked(fresh, dict(receipts, cache_fetched_at_utc=(now - timedelta(minutes=50)).isoformat()))
        days[0]['condition'] = '旁路自由文本'
        assert checked(fresh)[0]['condition'] == '天气现象待核实'
        days[0], days[1] = days[1], days[0]
        assert not checked(fresh)


def test_week_adapter_cache_and_api_have_identical_reference_point(
    authenticated_client, db_session, monkeypatch,
):
    """从合成上游协议经缓存到两版 API，核对原始极值和参考点均未变更。"""
    from datetime import timedelta
    from types import SimpleNamespace
    from core import weather
    from core.time_utils import today_local, utcnow
    from services import weather_service
    from forecast_week_cases import no_clinical_model

    source = weather_service.WeatherService()
    fills = []
    start = today_local()
    body = {
        'code': '200', 'updateTime': utcnow().isoformat(),
        'daily': [
            {'fxDate': (start + timedelta(days=i)).isoformat(), 'tempMax': str(33 + i),
             'tempMin': str(3 + i), 'humidity': '71', 'textDay': '晴'}
            for i in range(7)
        ]
    }

    def response(url, **kwargs):
        fills.append(kwargs['params']['location'])
        return SimpleNamespace(status_code=200, json=lambda: body)

    monkeypatch.setattr(weather, '_get_redis_client', lambda: None)
    monkeypatch.setattr(weather, 'get_weather_fetcher', lambda: source)
    monkeypatch.setattr(weather, 'is_demo_mode', lambda: False)
    monkeypatch.setattr(source, '_qweather_is_configured', lambda: True)
    monkeypatch.setattr(source, '_qweather_headers', lambda: {})
    monkeypatch.setattr(weather_service, 'reserve_qweather_request', lambda _: True)
    monkeypatch.setattr(weather_service.requests, 'get', response)
    monkeypatch.setattr('services.forecast_service.get_forecast_service', no_clinical_model)
    for path in ('/api/v1/forecast/7day', '/api/forecast/7day'):
        r = authenticated_client.post(path, json={}, headers={'X-CSRF-Token': 'test-csrf-token'})
        assert r.status_code == 200
        payload = r.get_json()
        assert payload['status'] == 'weather_only'
        assert payload['forecasts'][0]['temperature']['min'] == 3
        assert payload['forecasts'][-1]['temperature']['max'] == 39
        assert payload['forecasts'][2]['weather_signals'] == {
            'cold': True, 'cold_threshold': 5, 'heat': True, 'heat_threshold': 35,
        }
        assert payload['location'] == '都昌县参考点'
    assert fills == [source.canonical_location]

# -*- coding: utf-8 -*-
"""独立的 Open-Meteo 七天预报批次、口径和页面回归。"""
from copy import deepcopy
from datetime import timedelta, timezone
from email.utils import format_datetime

from core.time_utils import utcnow
from week_inputs import week, use_week

import pytest


class _Response:
    status_code = 200

    def __init__(self, payload):
        self.headers = {'Content-Type': 'application/json', 'Date': format_datetime(
            utcnow().astimezone(timezone.utc), usegmt=True)}
        self._payload = payload

    def json(self):
        return deepcopy(self._payload)


def _openmeteo_daily_payload(start_date, days=7):
    return {
        'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800, 'latitude': 29.27, 'longitude': 116.2,
        'daily_units': {'time': 'iso8601', 'temperature_2m_max': '°C', 'temperature_2m_min': '°C',
                        'precipitation_probability_max': '%', 'weather_code': 'wmo code'},
        'daily': {
            'time': [(start_date + timedelta(days=index)).isoformat() for index in range(days)],
            'temperature_2m_max': [34.0 + index for index in range(days)],
            'temperature_2m_min': [25.0 + index / 2 for index in range(days)],
            'precipitation_probability_max': [20 + index * 5 for index in range(days)],
            'weather_code': [1, 2, 3, 61, 63, 80, 95][:days],
        },
    }


@pytest.mark.parametrize(
    'mutate',
    (
        lambda payload: payload['daily']['temperature_2m_max'].__setitem__(0, float('nan')),
        lambda payload: payload['daily']['temperature_2m_min'].__setitem__(0, float('inf')),
        lambda payload: payload['daily']['temperature_2m_max'].__setitem__(0, 20),
        lambda payload: payload['daily']['precipitation_probability_max'].__setitem__(0, 101),
        lambda payload: payload['daily']['time'].__setitem__(0, 'invalid-date'),
        lambda payload: payload['daily'].__setitem__('weather_code', [1]),
    ),
    ids=('nan', 'inf', 'reversed-range', 'invalid-pop', 'invalid-date', 'missing-day'),
)
def test_openmeteo_daily_forecast_rejects_invalid_or_missing_values(app, monkeypatch, mutate):
    from core.time_utils import today_local
    from services import weather_service as weather_module

    payload = _openmeteo_daily_payload(today_local(), days=2)
    mutate(payload)
    with app.app_context():
        service = weather_module.WeatherService()
        monkeypatch.setattr(
            weather_module.requests,
            'get',
            lambda *_args, **_kwargs: _Response(payload),
        )

        assert service._get_openmeteo_forecast('都昌', days=2) == []


def test_openmeteo_daily_forecast_returns_only_valid_weather_fields(app, monkeypatch):
    from core.time_utils import today_local
    from services import weather_service as weather_module

    payload = _openmeteo_daily_payload(today_local(), days=2)
    with app.app_context():
        service = weather_module.WeatherService()
        monkeypatch.setattr(
            weather_module.requests,
            'get',
            lambda *_args, **_kwargs: _Response(payload),
        )

        result = service.get_openmeteo_daily_forecast('任意村', days=2)

    assert result['success'] is True
    assert result['meta']['source'] == 'Open-Meteo'
    assert len(result['daily']) == 2
    assert result['daily'][0]['precip_probability'] == 20.0
    assert result['daily'][0]['humidity'] is None
    assert result['daily'][0]['data_source'] == 'Open-Meteo'


def test_openmeteo_forecast_cache_is_provider_specific_and_duchang_canonical(
    app,
    db_session,
):
    from core.db_models import ForecastCache
    from core.time_utils import today_local
    from core.weather import get_openmeteo_forecast_with_cache, register_weather_fetcher

    calls = []
    entries, batch = week('Open-Meteo')

    class FakeFetcher:
        def get_openmeteo_daily_forecast(self, location, days=7):
            calls.append((location, days))
            return {
                'success': True,
                'daily': entries[:days],
                'meta': batch,
            }

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.extensions['redis_client'] = None
        register_weather_fetcher(FakeFetcher())

        first, first_cached, meta = get_openmeteo_forecast_with_cache('某个村', days=7)
        second, second_cached, _ = get_openmeteo_forecast_with_cache('另一个村', days=7)

        assert first == entries
        assert second == entries
        assert first_cached is False
        assert second_cached is True
        assert meta['source'] == 'Open-Meteo'
        assert calls == [('都昌县', 7)]
        cache = ForecastCache.query.filter_by(
            location='openmeteo-only:都昌县',
            days=7,
        ).one()
        assert cache.is_mock is False


@pytest.mark.parametrize('source', ['QWeather', 'Open-Meteo'])
def test_verified_week_keeps_temperatures_and_daily_attention_without_real_time_aqi(
    authenticated_client, monkeypatch, source,
):
    rows, meta = week(source)
    use_week(monkeypatch, rows, meta)
    response = authenticated_client.get('/forecast-7day')
    body = response.get_data(as_text=True)
    assert response.status_code == 200 and response.cache_control.no_store
    assert source in body and body.count('data-day=') == 7
    assert '暴露参考' in body and '预报最低 0°C' in body
    assert '预报最高 35°C' in body and '34.99°' in body
    assert 'NB2' not in body and '10% 回退' not in body
    if source == 'Open-Meteo':
        assert '取得于' in body and '小时概率最高 50%' in body and '预报降水 0.5 毫米' not in body
    else:
        assert '更新于' in body and '预报降水 0.5 毫米' in body and '小时概率最高 50%' not in body


def test_invalid_primary_falls_back_as_a_whole(authenticated_client, monkeypatch):
    broken, broken_meta = week()
    broken[6]['date'] = broken[5]['date']
    complete, meta = week('Open-Meteo')
    use_week(monkeypatch, complete, meta)
    monkeypatch.setattr('blueprints.tools.get_qweather_forecast_with_cache',
                        lambda *_a, **_k: (broken, False, broken_meta))
    body = authenticated_client.get('/forecast-7day').get_data(as_text=True)
    assert 'Open-Meteo · 取得于' in body
    assert body.count('data-day=') == 7 and '预报降水 0.5 毫米' not in body

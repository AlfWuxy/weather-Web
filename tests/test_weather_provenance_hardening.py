# -*- coding: utf-8 -*-
"""天气观测时效、canonical 身份与生产门回归测试。"""
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from config import DEFAULT_LOCATION
from core.weather_evidence import point_hash
import requests

from core.time_utils import today_local, utcnow


def _production_weather(**overrides):
    payload = {
        'temperature_range_source': 'daily', 'temperature_range_date': today_local().isoformat(),
        'temperature_range_updated_at': utcnow().isoformat(), 'temperature_estimated': False,
        'weather_point_hash': point_hash(DEFAULT_LOCATION),
        'wind_speed_unit': 'm/s', 'aqi_standard': 'cn-mee',
        'temperature': 36.0,
        'temperature_max': 39.0,
        'temperature_min': 27.0,
        'humidity': 70.0,
        'pressure': 1002.0,
        'weather_condition': '晴',
        'wind_speed': 2.0,
        'pm25': 20.0,
        'aqi': 45.0,
        'air_quality_available': True,
        'data_source': 'QWeather',
        'observed_at': utcnow().isoformat(),
        'air_observed_at': utcnow().isoformat(),
        'quality_version': 1,
        'is_mock': False,
    }
    payload.update(overrides)
    return payload


def _qweather_days(days=7):
    start = today_local()
    return [
        {
            'date': (start + timedelta(days=index)).isoformat(),
            'forecast_date': (start + timedelta(days=index)).isoformat(),
            'temperature_max': 34.0 + index,
            'temperature_min': 25.0 + index / 2,
            'temperature_mean': 29.5 + index * 0.75,
            'condition': '多云',
            'condition_night': '多云',
            'humidity': 65.0,
            'wind_speed': 3.0,
            'precip_probability': 10.0,
            'data_source': 'QWeather',
            'is_mock': False,
        }
        for index in range(days)
    ]


class _Response:
    status_code = 200

    def __init__(self, payload):
        from email.utils import format_datetime
        from services import weather_service as weather_module
        self.headers = {
            'Content-Type': 'application/json',
            'Date': format_datetime(weather_module.utcnow().astimezone(timezone.utc), usegmt=True),
        }
        self.payload = payload
        self.text = 'test response'

    def json(self):
        return deepcopy(self.payload)


def test_observation_freshness_rejects_missing_invalid_stale_and_future(app):
    from core.weather import is_weather_observation_fresh

    now = datetime(2026, 8, 27, 8, 0, tzinfo=timezone.utc)
    with app.app_context():
        app.config['WEATHER_OBSERVATION_MAX_AGE_MINUTES'] = 120
        app.config['WEATHER_OBSERVATION_FUTURE_TOLERANCE_MINUTES'] = 15

        assert is_weather_observation_fresh({}, now=now) is False
        assert is_weather_observation_fresh({'observed_at': 'damaged'}, now=now) is False
        assert is_weather_observation_fresh({'observed_at': '2026-08-27'}, now=now) is False
        assert is_weather_observation_fresh(
            {'observed_at': (now - timedelta(minutes=121)).isoformat()},
            now=now,
        ) is False
        assert is_weather_observation_fresh(
            {'observed_at': (now + timedelta(minutes=16)).isoformat()},
            now=now,
        ) is False
        assert is_weather_observation_fresh(
            {'observed_at': (now - timedelta(minutes=120)).isoformat()},
            now=now,
        ) is True
        assert is_weather_observation_fresh(
            {'observed_at': (now + timedelta(minutes=15)).isoformat()},
            now=now,
        ) is True


def test_freshness_config_override_is_applied(app):
    from core.weather import is_weather_observation_fresh, normalize_weather_observed_at

    now = datetime(2026, 8, 27, 8, 0, tzinfo=timezone.utc)
    with app.app_context():
        app.config['WEATHER_OBSERVATION_MAX_AGE_MINUTES'] = 10
        assert is_weather_observation_fresh(
            {'observed_at': (now - timedelta(minutes=11)).isoformat()},
            now=now,
        ) is False
        assert normalize_weather_observed_at(
            datetime(2026, 8, 27, 8, 0)
        ) == '2026-08-27T08:00:00+00:00'
        assert normalize_weather_observed_at(
            '2026-08-27T16:00:00'
        ) == '2026-08-27T08:00:00+00:00'


def test_air_quality_freshness_uses_independent_observation_time(
    app,
    monkeypatch,
):
    from core import weather as weather_module

    now = datetime(2026, 8, 27, 8, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(weather_module, 'utcnow', lambda: now)
    with app.app_context():
        app.config['WEATHER_OBSERVATION_MAX_AGE_MINUTES'] = 240
        app.config['AIR_QUALITY_OBSERVATION_MAX_AGE_MINUTES'] = 120
        fresh = _production_weather(
            observed_at=(now - timedelta(minutes=180)).isoformat(),
            air_observed_at=(now - timedelta(minutes=120)).isoformat(),
        )
        assert weather_module.is_air_quality_available(fresh) is True

        missing = dict(fresh)
        missing.pop('air_observed_at')
        assert weather_module.is_air_quality_available(missing) is False

        stale = dict(fresh)
        stale['air_observed_at'] = (now - timedelta(minutes=121)).isoformat()
        assert weather_module.is_air_quality_available(stale) is False


def test_legacy_zero_aqi_without_explicit_availability_is_untrusted():
    from core.weather import is_air_quality_available

    legacy = _production_weather(aqi=0, pm25=0)
    legacy.pop('air_quality_available')
    assert is_air_quality_available(legacy) is False
    assert is_air_quality_available(
        _production_weather(aqi=0, pm25=0, air_quality_available=True)
    ) is True


@pytest.mark.parametrize('timestamp_field', ('obsTime', 'validTime'))
def test_qweather_air_observation_time_is_parsed(
    app,
    monkeypatch,
    timestamp_field,
):
    from services import weather_service as weather_module

    observed_at = utcnow().replace(microsecond=0).isoformat()
    weather_payload = {
        'code': '200',
        'now': {
            'obsTime': observed_at,
            'temp': '30',
            'humidity': '65',
            'pressure': '1005',
            'text': '晴',
            'windSpeed': '2',
        },
    }
    air_payload = {
        timestamp_field: observed_at,
        'metadata': {'tag': 'opaque-cache-key'},
        'indexes': [{'code': 'cn-mee', 'aqi': 42, 'category': '优'}],
        'pollutants': [{'code': 'pm2p5', 'concentration': {'value': 18, 'unit': 'μg/m³'}}],
    }
    responses = iter([_Response(weather_payload), _Response(air_payload)])

    with app.app_context():
        service = weather_module.WeatherService()
        service.qweather_key = 'test-key'
        service.api_base_url = 'https://qweather.invalid'
        monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: True)
        monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
        monkeypatch.setattr(weather_module.requests, 'get', lambda *_args, **_kwargs: next(responses))
        monkeypatch.setattr(
            service,
            '_resolve_qweather_current_temperature_range',
            lambda _location: {},
        )

        result = service.get_current_weather('都昌')

    assert result['air_quality_available'] is True
    assert result['air_observed_at'] == observed_at
    assert result['pm25'] == 18.0
    assert result['aqi'] == 42


@pytest.mark.parametrize(
    'air_payload',
    [
        {'code': '200', 'now': {'pm2p5': '18', 'aqi': '42'}},
        {
            'code': '200',
            'updateTime': 'damaged',
            'now': {'pm2p5': '18', 'aqi': '42', 'pubTime': 'damaged'},
        },
    ],
    ids=['missing-time', 'invalid-time'],
)
def test_qweather_air_without_valid_observation_time_is_unavailable(
    app,
    monkeypatch,
    air_payload,
):
    from services import weather_service as weather_module

    observed_at = utcnow().replace(microsecond=0).isoformat()
    responses = iter([
        _Response({
            'code': '200',
            'now': {
                'obsTime': observed_at,
                'temp': '30',
                'humidity': '65',
                'pressure': '1005',
                'text': '晴',
                'windSpeed': '2',
            },
        }),
        _Response(air_payload),
    ])

    with app.app_context():
        service = weather_module.WeatherService()
        service.qweather_key = 'test-key'
        service.api_base_url = 'https://qweather.invalid'
        monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: True)
        monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
        monkeypatch.setattr(weather_module.requests, 'get', lambda *_args, **_kwargs: next(responses))
        monkeypatch.setattr(
            service,
            '_resolve_qweather_current_temperature_range',
            lambda _location: {},
        )

        result = service.get_current_weather('都昌')

    assert result['air_quality_available'] is False
    assert result['air_observed_at'] is None
    assert result['pm25'] is None
    assert result['aqi'] is None


def test_stale_current_cache_is_rejected_and_refetched_canonically(
    app,
    db_session,
):
    from core.db_models import WeatherCache
    from core.weather import get_weather_with_cache, register_weather_fetcher

    stale_payload = _production_weather()
    stale_payload.pop('observed_at')
    db_session.add(WeatherCache(
        location='都昌县',
        fetched_at=utcnow(),
        payload=json.dumps(stale_payload, ensure_ascii=False),
        is_mock=False,
    ))
    db_session.commit()
    calls = []

    class _Fetcher:
        def get_current_weather(self, location):
            calls.append(location)
            return _production_weather(location='都昌县')

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.config['QWEATHER_CANONICAL_LOCATION'] = '116.20,29.27'
        app.extensions['redis_client'] = None
        register_weather_fetcher(_Fetcher())
        weather, from_cache = get_weather_with_cache('北京')

    assert from_cache is False
    assert calls == ['都昌县']
    assert weather['location'] == '都昌县'
    assert weather['weather_location'] == '都昌县'
    assert weather['audience_location'] == '北京'
    stored = json.loads(WeatherCache.query.filter_by(location='都昌县').one().payload)
    assert stored['location'] == '都昌县'
    assert 'audience_location' not in stored


def test_sync_aliases_dedupe_to_one_canonical_location(app, monkeypatch):
    from services.pipelines import sync_weather_cache as pipeline

    monkeypatch.setattr(pipeline, 'app', app)
    with app.app_context():
        app.config['QWEATHER_CANONICAL_LOCATION'] = '116.20,29.27'
        assert list(pipeline._dedupe_locations([
            '都昌',
            '都昌县',
            '牛家垄周村',
            '北京',
            '116.20,29.27',
        ])) == ['都昌县']


def test_hot_day_history_uses_only_finite_canonical_quality_v1_rows(app, db_session):
    """合成同点、同日观测。旧表未记录日最高来源，不能只凭旧最高温计数。"""
    from core.db_models import WeatherData
    from core.weather import get_consecutive_hot_days

    target = today_local()
    db_session.add_all([
        WeatherData(
            date=target - timedelta(days=1),
            location='都昌县',
            temperature_max=38,
            temperature=36,
            observed_at=utcnow() - timedelta(days=1),
            data_source='QWeather',
            quality_version=1,
        ),
        WeatherData(
            date=target - timedelta(days=2),
            location='都昌县',
            temperature_max=float('inf'),
            data_source='QWeather',
            quality_version=1,
        ),
        WeatherData(
            date=target - timedelta(days=2),
            location='北京',
            temperature_max=39,
            data_source='QWeather',
            quality_version=1,
        ),
        WeatherData(
            date=target - timedelta(days=3),
            location='都昌县',
            temperature_max=39,
            data_source='QWeather',
            quality_version=0,
        ),
    ])
    db_session.commit()

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.config['QWEATHER_CANONICAL_LOCATION'] = '116.20,29.27'
        daily = {
            'temperature_range_date': target.isoformat(), 'temperature_range_source': 'daily',
            'temperature_range_updated_at': utcnow().isoformat(), 'temperature_estimated': False,
            'location': '都昌县',
        }
        assert get_consecutive_hot_days(
            '北京',
            target_date=target,
            today_max=39,
            weather_data=_production_weather(**daily),
        ) == 2
        assert get_consecutive_hot_days(
            '都昌',
            target_date=target,
            today_max=39,
            weather_data=_production_weather(
                data_source='Open-Meteo',
                air_quality_available=False,
                **daily,
            ),
        ) == 1


@pytest.mark.parametrize('provider', ('QWeather', 'Open-Meteo'))
def test_hourly_extremes_only_use_contiguous_local_hours(app, monkeypatch, provider):
    from services import weather_service as weather_module

    clock = datetime.fromisoformat('2026-08-27T19:30+08:00')
    monkeypatch.setattr(weather_module, 'utcnow', lambda: clock)
    monkeypatch.setattr(weather_module, 'today_local', lambda: clock.date())
    times = [clock.replace(minute=0) + timedelta(hours=h) for h in range(1, 25)]
    temps = [28, 29, 30, 31] + [45] * 20
    with app.app_context():
        service = weather_module.WeatherService()
        if provider == 'QWeather':
            payload = {
                'code': '200', 'updateTime': clock.isoformat(),
                'hourly': [{'fxTime': t.isoformat(), 'temp': v} for t, v in zip(times, temps)],
            }
            monkeypatch.setattr(service, '_fetch_qweather_hourly_24h_payload', lambda _loc: payload)
            summary = service._get_qweather_hourly_extremes(DEFAULT_LOCATION)
            payload['hourly'].pop(3)
            assert service._get_qweather_hourly_extremes(DEFAULT_LOCATION) == {}
        else:
            payload = {
                'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
                'latitude': 29.28, 'longitude': 116.23,
                'current': {'time': '2026-08-27T19:15', 'temperature_2m': 32.2},
                'current_units': {'time': 'iso8601', 'temperature_2m': '°C'},
                'hourly_units': {'time': 'iso8601', 'temperature_2m': '°C'},
                'hourly': {'time': [t.strftime('%Y-%m-%dT%H:%M') for t in times],
                           'temperature_2m': list(temps)},
            }
            monkeypatch.setattr(weather_module.requests, 'get', lambda *_args, **_kwargs: _Response(payload))
            summary = service._get_openmeteo_weather()
            payload['hourly']['time'].pop(3)
            payload['hourly']['temperature_2m'].pop(3)
            assert service._get_openmeteo_weather()['temperature_max'] is None
        assert summary['temperature_max'] == 31 and summary['temperature_min'] == 28
        assert summary['temperature_range_confidence'] == 'low'
        assert summary['temperature_range_source'] == 'hourly'
        assert summary['temperature_range_hours'] == [[t.isoformat(), v] for t, v in zip(times[:4], temps[:4])]


def test_qweather_daily_zero_must_be_local_today(app, monkeypatch):
    from services import weather_service as weather_module

    tomorrow = today_local() + timedelta(days=1)
    with app.app_context():
        service = weather_module.WeatherService()
        service.qweather_key = 'test-key'
        service.api_base_url = 'https://qweather.invalid'
        monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: True)
        monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
        monkeypatch.setattr(
            weather_module.requests,
            'get',
            lambda *_args, **_kwargs: _Response({
                'code': '200', 'updateTime': utcnow().isoformat(),
                'daily': [{
                    'fxDate': tomorrow.isoformat(),
                    'tempMax': '39',
                    'tempMin': '27',
                }],
            }),
        )

        assert service._get_qweather_today_extremes('116.20,29.27') == {}


def test_current_providers_require_upstream_observation_time(app, monkeypatch):
    from services import weather_service as weather_module

    with app.app_context():
        service = weather_module.WeatherService()
        service.qweather_key = 'test-key'
        service.api_base_url = 'https://qweather.invalid'
        monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: True)
        monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
        monkeypatch.setattr(
            weather_module.requests,
            'get',
            lambda *_args, **_kwargs: _Response({
                'code': '200',
                'now': {'temp': '30', 'humidity': '65'},
            }),
        )
        monkeypatch.setattr(
            service,
            '_get_fallback_weather',
            lambda *_args, **_kwargs: {'data_source': 'fallback'},
        )
        assert service.get_current_weather('都昌') == {'data_source': 'fallback'}

        openmeteo = {
            'current': {
                'temperature_2m': 30,
                'relative_humidity_2m': 65,
                'surface_pressure': 1005,
                'weather_code': 1,
                'wind_speed_10m': 2,
            },
            'daily': {
                'time': [today_local().isoformat()],
                'temperature_2m_max': [34],
                'temperature_2m_min': [24],
            },
        }
        monkeypatch.setattr(
            weather_module.requests,
            'get',
            lambda *_args, **_kwargs: _Response(openmeteo),
        )
        assert service._get_openmeteo_weather('都昌') is None


def test_wmo_code_rejects_fractional_boolean_and_nonfinite(app):
    from services.weather_service import WeatherService

    with app.app_context():
        service = WeatherService()
        assert service._parse_wmo_code(1) == 1
        assert service._parse_wmo_code(1.5) is None
        assert service._parse_wmo_code(True) is None
        assert service._parse_wmo_code(float('nan')) is None


@pytest.mark.parametrize('failure_kind', ('budget', 'http_403', 'timeout'))
def test_qweather_forecast_failures_use_negative_cache(
    app,
    db_session,
    failure_kind,
):
    from core import weather as weather_module

    calls = []

    class _Fetcher:
        def get_qweather_daily_forecast(self, _location, days=7):
            calls.append(days)
            if failure_kind == 'timeout':
                raise requests.Timeout('test timeout')
            error = (
                'qweather_budget_exhausted'
                if failure_kind == 'budget'
                else 'http_403'
            )
            return {
                'success': False,
                'daily': [],
                'meta': {'source': None, 'error': error},
            }

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.config['QWEATHER_CANONICAL_LOCATION'] = '116.20,29.27'
        app.config['QWEATHER_FORECAST_NEGATIVE_CACHE_SECONDS'] = 120
        app.extensions['redis_client'] = None
        weather_module._QWEATHER_FORECAST_NEGATIVE_CACHE.clear()
        weather_module.register_weather_fetcher(_Fetcher())

        first, first_cached, first_meta = weather_module.get_qweather_forecast_with_cache(
            '牛家垄周村',
            days=7,
        )
        second, second_cached, second_meta = weather_module.get_qweather_forecast_with_cache(
            '北京',
            days=7,
        )

    assert first == second == []
    assert first_cached is False
    assert second_cached is True
    assert calls == [7]
    assert first_meta['source'] is None
    assert second_meta['source'] is None
    assert first_meta['negative_cache'] is True
    assert second_meta['negative_cache'] is True
    assert first_meta['retry_after_seconds'] == 120


def test_qweather_forecast_damaged_meta_is_negative_cached(app, db_session):
    from core import weather as weather_module

    calls = []

    class _Fetcher:
        def get_qweather_daily_forecast(self, _location, days=7):
            calls.append(days)
            return {
                'success': True,
                'daily': _qweather_days(days),
                'meta': ['damaged'],
            }

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.config['QWEATHER_CANONICAL_LOCATION'] = '116.20,29.27'
        app.extensions['redis_client'] = None
        weather_module._QWEATHER_FORECAST_NEGATIVE_CACHE.clear()
        weather_module.register_weather_fetcher(_Fetcher())
        first = weather_module.get_qweather_forecast_with_cache('都昌', days=7)
        second = weather_module.get_qweather_forecast_with_cache('都昌县', days=7)

    assert first[0] == second[0] == []
    assert first[2]['error'] == 'invalid_meta'
    assert first[2]['source'] is None
    assert second[1] is True
    assert calls == [7]


def test_forecast_cards_reject_nan_score_and_tolerate_damaged_nested_meta():
    from services.forecast_cards import build_forecast_cards

    days = _qweather_days(1)
    health = [{
        'date': days[0]['date'],
        'composite_exposure': {
            'final_score': float('nan'),
            'components': ['damaged'],
            'inputs': 'damaged',
        },
        'visits': 'damaged',
        'predictability': ['damaged'],
    }]

    cards = build_forecast_cards(days, health, today_local())

    assert len(cards) == 1
    assert cards[0]['risk_available'] is False
    assert cards[0]['risk_score'] is None
    assert cards[0]['risk_label'] == '待计算'


def test_dashboard_passes_latest_three_family_members_for_current_user_only(
    authenticated_client,
    db_session,
    monkeypatch,
):
    from core.db_models import FamilyMember, User

    owner = User.query.filter_by(username='testuser').one()
    outsider = User(username='dashboard-family-outsider', role='user')
    outsider.set_password('testpass')
    db_session.add(outsider)
    db_session.flush()
    base_time = utcnow()
    db_session.add_all([
        FamilyMember(
            user_id=owner.id,
            name=f'家人{index}',
            created_at=base_time + timedelta(seconds=index),
        )
        for index in range(4)
    ] + [
        FamilyMember(
            user_id=outsider.id,
            name='外部账号家人',
            created_at=base_time + timedelta(seconds=10),
        ),
    ])
    db_session.commit()
    captured = {}

    def _capture_template(template_name, **context):
        captured['template'] = template_name
        captured.update(context)
        return 'dashboard-ok'

    monkeypatch.setattr(
        'services.user.dashboard_service.render_template',
        _capture_template,
    )

    response = authenticated_client.get('/dashboard')

    assert response.status_code == 200
    assert captured['template'] == 'user_dashboard.html'
    assert [member.name for member in captured['family_members']] == [
        '家人3',
        '家人2',
        '家人1',
    ]


@pytest.mark.parametrize('change', [
    {'location': '北京'}, {'weather_location': '异地'}, {'location_code': '0,0'},
    {'reference_code': 'zhouxi'}, {'success': False}, {'error': True}, {'is_stale': True},
    {'temperature_unit': '°F'}, {'weather_point_hash': '0' * 64},
    {'expires_at': '2020-01-01T00:00:00+08:00'}, {'fetched_at': '2098-01-01T00:00:00+08:00'},
])
def test_other_source_is_not_relabelled_and_cached(app, db_session, monkeypatch, change):
    from core import weather
    from core.db_models import WeatherCache

    class Provider:
        def get_current_weather(self, location):
            assert location == '都昌县'
            return _production_weather(**change)
    with app.app_context():
        app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=DEFAULT_LOCATION)
        monkeypatch.setattr(weather, 'get_weather_fetcher', lambda: Provider())
        monkeypatch.setattr(weather, '_get_redis_client', lambda: None)
        monkeypatch.setattr(weather, '_redis_set_json', lambda *args: pytest.fail('不能缓存冲突天气'))
        raw, cached = weather.get_weather_with_cache('都昌')
        assert not cached and raw['data_source'] == 'Unavailable' and raw.get('temperature') is None
        assert WeatherCache.query.count() == 0


def test_hourly_precipitation_belongs_to_interval_ending_at_next_tick():
    from core.heat_inputs import LOCAL
    from core.weather_evidence import normalize_hours
    base = datetime(2026, 8, 27, 23, tzinfo=LOCAL)
    ticks = [(base + timedelta(hours=i)).strftime('%Y-%m-%dT%H:%M') for i in range(5)]
    raw = {
        'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
        'hourly_units': {'time': 'iso8601', 'temperature_2m': '°C', 'precipitation_probability': '%'},
        'hourly': {'time': ticks, 'temperature_2m': [1, 2, 3, 4, 5],
                   'precipitation_probability': [99, 0, 42, 100, 77]},
    }
    rows = normalize_hours(raw, at=base)
    assert [r['hour'] for r in rows] == [23, 0, 1, 2, 3]
    assert [r['temperature'] for r in rows] == [1, 2, 3, 4, 5]
    assert [r['precip_probability'] for r in rows] == [0, 42, 100, 77, None]
    for key in ('time', 'temperature_2m', 'precipitation_probability'):
        raw['hourly'][key].pop(2)
    assert normalize_hours(raw, at=base) == []


def test_midnight_discards_old_hour_summary_but_retains_clocked_series(app, monkeypatch):
    from core import weather
    from core.heat_inputs import LOCAL
    now = datetime(2026, 8, 28, 0, 2, tzinfo=LOCAL)
    issue = (now - timedelta(minutes=5)).isoformat()
    monkeypatch.setattr(weather, 'utcnow', lambda: now)
    monkeypatch.setattr(weather, 'today_local', lambda: now.date())
    raw = _production_weather(
        temperature_range_source='hourly', temperature_estimated=True,
        temperature_range_date='2026-08-27', temperature_range_updated_at=issue,
        temperature_range_hours=[['2026-08-27T23:00:00+08:00', 38]],
        hourly_series=[{'time': (now.replace(minute=0) + timedelta(hours=i)).isoformat(),
                        'temperature': i, 'data_source': 'QWeather', 'update_time': issue}
                       for i in range(1, 25)],
    )
    with app.app_context():
        result = weather._weather_payload_for_caller(raw, '都昌县')
    assert result['temperature_max'] is None and result['temperature_range_date'] is None
    assert result['temperature_range_source'] == 'unavailable' and 'temperature_range_hours' not in result
    assert result['hourly_temps'] == list(range(1, 25)) and len(result['hourly_series']) == 24

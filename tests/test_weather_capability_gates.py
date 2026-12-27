# -*- coding: utf-8 -*-
"""天气来源能力门与持久化边界回归测试。"""
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from config import DEFAULT_LOCATION
from core.heat_inputs import LOCAL
from core.time_utils import today_local, utcnow
from core.weather_evidence import point_hash


QWEATHER_COMPLETE = {
    'temperature': 33.0,
    'temperature_range_source': 'daily',
    'temperature_estimated': False,
    'temperature_range_date': today_local().isoformat(),
    'temperature_range_updated_at': utcnow().isoformat(),
    'weather_point_hash': point_hash(DEFAULT_LOCATION),
    'aqi_standard': 'cn-mee',
    'wind_speed_unit': 'm/s',
    'temperature_max': 37.0,
    'temperature_min': 26.0,
    'humidity': 68.0,
    'pressure': 1006.0,
    'weather_condition': '晴',
    'wind_speed': 3.2,
    'pm25': 18.0,
    'aqi': 42,
    'air_quality_available': True,
    'observed_at': datetime.now(timezone.utc).isoformat(),
    'air_observed_at': datetime.now(timezone.utc).isoformat(),
    'is_mock': False,
    'data_source': 'QWeather',
}

OPENMETEO_COMPLETE = {
    **QWEATHER_COMPLETE,
    'pm25': None,
    'aqi': None,
    'air_quality_available': False,
    'data_source': 'Open-Meteo',
}


class _Response:
    status_code = 200

    def __init__(self, payload):
        from email.utils import format_datetime
        from services import weather_service as weather_module
        self.headers = {
            'Content-Type': 'application/json',
            'Date': format_datetime(weather_module.utcnow().astimezone(timezone.utc), usegmt=True),
        }
        self._payload = payload

    def json(self):
        return deepcopy(self._payload)


def _openmeteo_current_payload():
    return {
        'latitude': 29.279436, 'longitude': 116.23272,
        'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
        'current_units': {
            'time': 'iso8601', 'temperature_2m': '°C', 'relative_humidity_2m': '%',
            'surface_pressure': 'hPa', 'weather_code': 'wmo code', 'wind_speed_10m': 'km/h',
        },
        'daily_units': {
            'time': 'iso8601', 'temperature_2m_max': '°C', 'temperature_2m_min': '°C',
        },
        'current': {
            'time': utcnow().astimezone(LOCAL).replace(tzinfo=None).isoformat(timespec='minutes'),
            'temperature_2m': 33.4,
            'relative_humidity_2m': 66,
            'surface_pressure': 1008,
            'weather_code': 1,
            'wind_speed_10m': 4.2,
        },
        'daily': {
            'time': [today_local().isoformat()],
            'temperature_2m_max': [37.1],
            'temperature_2m_min': [26.2],
        },
    }


def test_capability_gates_split_display_heat_air_and_qweather():
    from core.weather import (
        is_air_quality_available,
        is_heat_action_weather_ready,
        is_live_observational_weather,
        is_qweather_online_weather,
        is_qweather_production_ready,
    )

    assert is_live_observational_weather(QWEATHER_COMPLETE) is True
    assert is_heat_action_weather_ready(QWEATHER_COMPLETE) is True
    assert is_air_quality_available(QWEATHER_COMPLETE) is True
    assert is_qweather_online_weather(QWEATHER_COMPLETE) is True
    assert is_qweather_production_ready(QWEATHER_COMPLETE) is True

    assert is_live_observational_weather(OPENMETEO_COMPLETE) is True
    assert is_heat_action_weather_ready(OPENMETEO_COMPLETE) is True
    assert is_air_quality_available(OPENMETEO_COMPLETE) is False
    assert is_qweather_online_weather(OPENMETEO_COMPLETE) is False
    assert is_qweather_production_ready(OPENMETEO_COMPLETE) is False


@pytest.mark.parametrize(
    ('field', 'value'),
    (
        ('temperature', float('nan')),
        ('temperature', float('inf')),
        ('temperature', 75),
        ('humidity', -1),
        ('humidity', 101),
        ('temperature_max', 70),
        ('temperature_min', -100),
    ),
)
def test_capability_gates_reject_non_finite_and_out_of_range_values(field, value):
    from core.weather import is_heat_action_weather_ready, is_live_observational_weather

    payload = dict(OPENMETEO_COMPLETE)
    payload[field] = value

    assert is_heat_action_weather_ready(payload) is False
    if field == 'temperature':
        assert is_live_observational_weather(payload) is False


def test_capability_gates_reject_mock_demo_and_reversed_temperature_range():
    from core.weather import is_heat_action_weather_ready, is_live_observational_weather

    for flag in ('is_mock', 'is_demo'):
        payload = dict(OPENMETEO_COMPLETE)
        payload[flag] = True
        assert is_live_observational_weather(payload) is False
        assert is_heat_action_weather_ready(payload) is False

    reversed_range = dict(OPENMETEO_COMPLETE, temperature_max=20, temperature_min=30)
    assert is_heat_action_weather_ready(reversed_range) is False


def test_all_basic_heat_paths_forward_current_weather_to_hot_day_history_gate():
    """允许 Open-Meteo 的入口必须把来源交给连续高温历史门。"""
    import ast
    import inspect
    import textwrap

    from services import public_service
    from services.user import caregiver_service, community_service

    functions = (
        public_service._build_action_context,
        public_service.render_public_risk_page,
        caregiver_service._load_heat_risk,
        caregiver_service._build_pair_management_context,
        community_service._load_heat_risk,
    )
    for function in functions:
        tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, 'id', None) == 'get_consecutive_hot_days'
        ]
        assert calls, f'{function.__name__} 应调用连续高温历史门'
        assert all(
            any(keyword.arg == 'weather_data' for keyword in call.keywords)
            for call in calls
        ), f'{function.__name__} 必须传入当前天气来源'


def test_air_quality_gate_rejects_missing_nonfinite_and_estimated_values():
    from core.weather import is_air_quality_available

    for field, value in (
        ('aqi', None),
        ('pm25', None),
        ('aqi', float('nan')),
        ('pm25', float('inf')),
        ('aqi', 501),
        ('pm25', -1),
    ):
        payload = dict(QWEATHER_COMPLETE)
        payload[field] = value
        assert is_air_quality_available(payload) is False

    estimated = dict(QWEATHER_COMPLETE, aqi_estimated=True)
    assert is_air_quality_available(estimated) is False


def test_openmeteo_current_weather_uses_none_for_air_quality(app, monkeypatch):
    from services import weather_service as weather_module

    with app.app_context():
        service = weather_module.WeatherService()
        monkeypatch.setattr(
            weather_module.requests,
            'get',
            lambda *_args, **_kwargs: _Response(_openmeteo_current_payload()),
        )

        result = service._get_openmeteo_weather('都昌')

    assert result['data_source'] == 'Open-Meteo'
    assert result['aqi'] is None
    assert result['pm25'] is None
    assert result['air_quality_available'] is False
    assert result['temperature'] == 33.4
    assert result['humidity'] == 66.0


@pytest.mark.parametrize(
    ('field', 'value'),
    (
        ('temperature_2m', None),
        ('temperature_2m', float('nan')),
        ('relative_humidity_2m', float('inf')),
        ('relative_humidity_2m', 101),
        ('surface_pressure', 500),
        ('wind_speed_10m', -1),
        ('weather_code', None),
        ('weather_code', 4),
    ),
)
def test_openmeteo_current_weather_rejects_missing_invalid_fields(app, monkeypatch, field, value):
    from services import weather_service as weather_module

    payload = _openmeteo_current_payload()
    payload['current'][field] = value
    with app.app_context():
        service = weather_module.WeatherService()
        monkeypatch.setattr(
            weather_module.requests,
            'get',
            lambda *_args, **_kwargs: _Response(payload),
        )

        result = service._get_openmeteo_weather('都昌')
        if field == 'temperature_2m':
            assert result is None
        else:
            assert result['temperature'] == 33.4
            target = {'weather_code': 'weather_condition', 'wind_speed_10m': 'wind_speed',
                      'surface_pressure': 'pressure', 'relative_humidity_2m': 'humidity'}[field]
            assert result[target] is None
            if field == 'relative_humidity_2m':
                from core.weather import is_heat_action_weather_ready
                assert is_heat_action_weather_ready(result) is False


@pytest.mark.parametrize(
    'payload',
    (
        {**OPENMETEO_COMPLETE, 'is_mock': True, 'data_source': 'Mock'},
        OPENMETEO_COMPLETE,
        {key: value for key, value in QWEATHER_COMPLETE.items() if key != 'pressure'},
        {key: value for key, value in QWEATHER_COMPLETE.items() if key != 'data_source'},
    ),
    ids=('mock', 'openmeteo', 'incomplete-qweather', 'missing-provenance'),
)
def test_sync_weather_cache_never_upserts_untrusted_daily_weather(
    app,
    db_session,
    monkeypatch,
    payload,
):
    from core.db_models import WeatherCache, WeatherData
    from services.pipelines import sync_weather_cache as pipeline

    class FakeWeatherService:
        def get_current_weather(self, _location):
            return dict(payload)

    monkeypatch.setattr(pipeline, 'app', app)
    monkeypatch.setattr(pipeline, 'WeatherService', FakeWeatherService)

    result = pipeline.sync_weather_cache(locations=['都昌县'], update_daily=True)

    assert result['updated'] == 1
    assert result['daily_updated'] == 0
    assert result['daily_skipped'] == 1
    assert WeatherData.query.count() == 0
    cache = WeatherCache.query.filter_by(location='都昌县').one()
    assert json.loads(cache.payload).get('data_source') == payload.get('data_source')


def test_sync_weather_cache_keeps_complete_qweather_daily_path(
    app,
    db_session,
    monkeypatch,
):
    from core.db_models import WeatherData
    from services.pipelines import sync_weather_cache as pipeline

    class FakeWeatherService:
        def get_current_weather(self, _location):
            return dict(QWEATHER_COMPLETE)

    monkeypatch.setattr(pipeline, 'app', app)
    monkeypatch.setattr(pipeline, 'WeatherService', FakeWeatherService)

    result = pipeline.sync_weather_cache(locations=['都昌县'], update_daily=True)

    assert result['updated'] == 1
    assert result['daily_updated'] == 1
    assert result['daily_skipped'] == 0
    record = WeatherData.query.one()
    assert record.temperature_max == 37.0
    assert record.aqi == 42


def test_dashboard_openmeteo_only_displays_and_runs_basic_heat_action(
    authenticated_client,
    db_session,
    monkeypatch,
):
    from core.db_models import WeatherAlert, WeatherData
    from core.time_utils import today_local

    captured = {}
    heat_calls = []
    batch = {'forecast_point_hash': point_hash(DEFAULT_LOCATION), 'update_time': utcnow().isoformat(),
             'update_time_kind': 'retrieved'}
    meta = dict(batch, source='Open-Meteo', location_code=DEFAULT_LOCATION)
    openmeteo_days = [
        {
            'date': (today_local() + timedelta(days=index)).isoformat(),
            'temperature_max': 34 + index,
            'temperature_min': 25 + index / 2,
            'condition': '晴',
            **batch, 'precip_probability': 20 + index, 'temperature_unit': '°C',
            'grid_latitude': 29.27, 'grid_longitude': 116.20,
            'data_source': 'Open-Meteo',
            'is_mock': False,
        }
        for index in range(7)
    ]

    def fake_render(template_name, **context):
        captured['template'] = template_name
        captured.update(context)
        return 'dashboard-ok'

    monkeypatch.setattr(
        'services.user.dashboard_service.get_weather_with_cache',
        lambda _location: (dict(OPENMETEO_COMPLETE, grid_latitude=29.27, grid_longitude=116.20), False),
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda _location, days=7: ([], False, {'source': 'QWeather'}),
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_openmeteo_forecast_with_cache',
        lambda _location, days=7: (openmeteo_days[:days], False, meta),
    )
    # 可以使用可核对的预报极值，但不得进入机构或官方预警链。
    monkeypatch.setattr(
        'services.forecast_service.ForecastService.forecast_clinic_day',
        lambda *_a, **_k: pytest.fail('首页不能调用机构预测'),
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_consecutive_hot_days',
        lambda *_args, **_kwargs: 0,
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.HeatActionService.calculate_heat_risk',
        lambda _self, weather_data, **_kwargs: heat_calls.append(weather_data) or {
            'risk_level': 'medium', 'risk_score': 52.0, 'status': 'ok', 'active_hazards': ['heat'],
        },
    )
    monkeypatch.setattr('services.user.dashboard_service.render_template', fake_render)
    monkeypatch.setattr(
        'services.weather_service.WeatherService.identify_extreme_weather',
        lambda *_args, **_kwargs: pytest.fail('Open-Meteo 不得进入官方极端天气识别链'),
    )
    monkeypatch.setattr(
        'services.weather_service.WeatherService.generate_weather_alert',
        lambda *_args, **_kwargs: pytest.fail('Open-Meteo 不得生成官方 WeatherAlert'),
    )

    response = authenticated_client.get('/dashboard')

    assert response.status_code == 200
    assert heat_calls and heat_calls[0]['data_source'] == 'Open-Meteo'
    assert captured['template'] == 'user_dashboard.html'
    assert captured['weather_available'] is True
    assert captured['display_weather_available'] is True
    assert captured['heat_action_weather_ready'] is True
    assert captured['air_quality_available'] is False
    assert captured['qweather_production_ready'] is False
    assert captured['weather_source_label'] == 'Open-Meteo'
    assert len(captured['forecast_days']) == 7
    assert all(day['risk_available'] is True for day in captured['forecast_days'])
    assert all(day['data_source'] == 'Open-Meteo' for day in captured['forecast_days'])
    assert all(day['probability_high_visits'] is None for day in captured['forecast_days'])
    assert captured['forecast_days'][1]['signals'][0]['code'] == 'heat'
    assert WeatherData.query.count() == 0
    assert WeatherAlert.query.count() == 0


def test_dispatch_enforces_quiet_hours_and_allows_official_red_cap(
    app,
    db_session,
    monkeypatch,
):
    from datetime import timezone
    from core.db_models import AlertDelivery, FamilyMember, FamilyMemberProfile, Pair, User
    from core.security import hash_short_code
    from core.time_utils import utcnow
    from services.push import dispatch as dispatch_mod

    app.config["DEMO_MODE"] = False
    with app.app_context():
        user = User(username='quiet_push_user', role='user', wxpusher_uid='UID_QUIET', push_enabled=True)
        user.set_password('pw123456')
        db_session.add(user)
        db_session.flush()
        member = FamilyMember(user_id=user.id, name='睡眠测试老人')
        db_session.add(member)
        db_session.flush()
        db_session.add(FamilyMemberProfile(
            member_id=member.id,
            alert_enabled=True,
            privacy_level='family',
            quiet_hours='22:00-07:00',
        ))
        db_session.add(Pair(
            caregiver_id=user.id,
            member_id=member.id,
            community_code='都昌',
            location_query='都昌',
            elder_code='quiet-elder',
            short_code='66110022',
            short_code_hash=hash_short_code('66110022'),
            status='active',
            last_active_at=utcnow(),
        ))
        db_session.commit()

        sent = []
        monkeypatch.setattr(
            dispatch_mod,
            'wxpusher_send',
            lambda *args, **kwargs: sent.append((args, kwargs)) or {'ok': True},
        )
        # 北京时间 23:30，在静默时段。
        night_utc = datetime(2026, 7, 15, 15, 30, tzinfo=timezone.utc)
        live_hot = {
            **QWEATHER_COMPLETE,
            'observed_at': utcnow().isoformat(),
            'temperature': 36.0,
            'temperature_max': 38.0,
            'temperature_min': 27.0,
        }
        monkeypatch.setattr(dispatch_mod, 'get_weather_with_cache', lambda _loc: (live_hot, False))
        monkeypatch.setattr(dispatch_mod, 'get_warning_snapshot', lambda _loc: {'status': 'unavailable'})

        res_suppressed = dispatch_mod.dispatch_alerts(now=night_utc)
        assert res_suppressed['deliveries'] == 0
        assert res_suppressed['skipped_quiet_hours'] == 1
        assert sent == []
        assert AlertDelivery.query.count() == 0

        red_warning = [{
            'id': 'red', 'message_type': 'alert', 'supersedes': [], 'urgency': 'Immediate',
            'certainty': 'Likely', 'sender': '测试气象台', 'instruction': '', 'onset_time': '',
            'issued_time': '2026-07-15T19:00:00+08:00',
            'title': '高温红色预警',
            'level': '红色',
            'severity': 'Extreme',
            'type': '高温',
            'text': '官方红色预警测试',
            'start_time': '2026-07-15T20:00:00+08:00',
            'end_time': '2026-07-16T08:00:00+08:00',
        }]
        from services.weather_alerts import current_snapshot
        snapshot = current_snapshot(
            {'zero': False, 'messages': red_warning, 'attributions': ['测试来源']},
            night_utc, night_utc, night_utc + timedelta(minutes=20)
        )
        monkeypatch.setattr(dispatch_mod, 'get_warning_snapshot', lambda _loc: snapshot)
        res_urgent = dispatch_mod.dispatch_alerts(now=night_utc)
        assert res_urgent['deliveries'] == 1
        assert len(sent) == 1


def test_dispatch_triggers_next_two_days_prep_without_today_threshold_and_fails_closed_on_mock(
    app,
    db_session,
    monkeypatch,
):
    from datetime import timezone
    from core.db_models import Pair, User, WeatherAlert
    from core.security import hash_short_code
    from core.time_utils import utcnow
    from services.push import dispatch as dispatch_mod

    app.config["DEMO_MODE"] = False
    with app.app_context():
        user = User(username='prep_push_user', role='user', wxpusher_uid='UID_PREP', push_enabled=True)
        user.set_password('pw123456')
        db_session.add(user)
        db_session.flush()
        db_session.add(Pair(
            caregiver_id=user.id,
            community_code='都昌',
            location_query='都昌',
            elder_code='prep-elder',
            short_code='66110033',
            short_code_hash=hash_short_code('66110033'),
            status='active',
            last_active_at=utcnow(),
        ))
        db_session.commit()

        day_utc = datetime(2026, 11, 20, 4, 0, tzinfo=timezone.utc)
        mild_today = {
            **QWEATHER_COMPLETE,
            'observed_at': utcnow().isoformat(),
            'temperature': 21.0,
            'temperature_max': 23.0,
            'temperature_min': 14.0,
        }
        prep_forecast = [
            {"date": f"2026-11-{day}", "temperature_max": high, "temperature_min": low,
             "is_mock": False, "data_source": "QWeather", "update_time": day_utc.isoformat(),
             "forecast_point_hash": point_hash(DEFAULT_LOCATION), "temperature_unit": "°C", "update_time_kind": "provider"}
            for day, high, low in ((20, 23.0, 14.0), (21, 12.0, 3.5), (22, 11.0, 2.5))
        ]
        metadata = {"source": "QWeather", "location_code": app.config["QWEATHER_CANONICAL_LOCATION"],
                    "update_time": day_utc.isoformat(), "update_time_kind": "provider",
                    "forecast_point_hash": point_hash(DEFAULT_LOCATION)}
        sent = []
        monkeypatch.setattr(dispatch_mod, 'get_warning_snapshot', lambda _loc: {'status': 'unavailable'})
        monkeypatch.setattr(
            dispatch_mod,
            'wxpusher_send',
            lambda *args, **kwargs: sent.append((args, kwargs)) or {'ok': True},
        )

        # 缺少真实来源时不触发。
        monkeypatch.setattr(dispatch_mod, 'get_weather_with_cache', lambda _loc: ({**mild_today, 'is_mock': True}, False))
        monkeypatch.setattr(
            dispatch_mod,
            'get_qweather_forecast_with_cache',
            lambda _loc, days=7: (prep_forecast, False, {'source': 'mock', 'is_mock': True}),
        )
        res_mock = dispatch_mod.dispatch_alerts(now=day_utc)
        assert res_mock['deliveries'] == 0

        # 明后天按当地自然日核验，不声称是逐小时预测。
        monkeypatch.setattr(dispatch_mod, 'get_weather_with_cache', lambda _loc: (mild_today, False))
        monkeypatch.setattr(
            dispatch_mod,
            'get_qweather_forecast_with_cache',
            lambda _loc, days=7: (prep_forecast, False, metadata),
        )
        res_prep = dispatch_mod.dispatch_alerts(now=day_utc)
        assert res_prep['deliveries'] == 1
        alert = WeatherAlert.query.filter_by(source='ForecastPrep').one()
        assert alert.alert_type == 'cold_prep_48h'
        assert '明后天备勤提醒' in sent[0][1]['content']
        assert '2026-11-21' in sent[0][1]['content'] and '2026-11-22' in sent[0][1]['content']
        assert '寒潮' not in sent[0][1]['content']


def test_dashboard_forecasts_without_realtime_aqi_unblocks_medication_reminder_and_cold_cards(
    app,
    authenticated_client,
    db_session,
    monkeypatch,
):
    from core.db_models import FamilyMember, MedicationReminder, User
    from core.time_utils import today_local, utcnow
    from services.user._common import _action_plan

    cold_actions = _action_plan('高风险', weather_data=dict(QWEATHER_COMPLETE, temperature=2.0, temperature_min=2.0, temperature_max=7.0))
    cold_ids = [item['id'] for item in cold_actions]
    assert 'cold_morning_peak' in cold_ids
    assert 'cold_indoor_warmth' in cold_ids
    assert 'cold_bp_meds' in cold_ids
    assert any('18°C' in item['title'] for item in cold_actions)
    assert any('切勿自行停药' in item['title'] or '切勿自行停药' in item['detail'] for item in cold_actions)

    user = User.query.filter_by(username='testuser').one()
    user.has_chronic_disease = False
    member = FamilyMember(user_id=user.id, name='未填慢病长辈', chronic_diseases=None)
    db_session.add(member)
    db_session.flush()
    db_session.add(MedicationReminder(
        user_id=user.id,
        member_id=member.id,
        medicine_name='氨氯地平',
        dosage='5mg',
        time_of_day='08:00',
        is_active=True,
        weather_triggers='{"high_temp": 30}',
    ))
    db_session.commit()

    start = today_local()
    live_no_aqi = {
        **QWEATHER_COMPLETE,
        'temperature': 33.0,
        'temperature_max': 35.0,
        'temperature_min': 26.0,
        'humidity': 68.0,
        'pressure': 1006.0,
        'wind_speed': 2.4,
        'weather_condition': '晴',
        'data_source': 'QWeather',
        'observed_at': utcnow().isoformat(),
        'quality_version': 1,
        'is_mock': False,
        'aqi': None,
        'pm25': None,
        'air_quality_available': False,
    }
    batch = {'forecast_point_hash': point_hash(DEFAULT_LOCATION), 'update_time': utcnow().isoformat(),
             'update_time_kind': 'provider'}
    meta = dict(batch, source='QWeather', location_code=DEFAULT_LOCATION)
    qweather_days = [
        {
            'date': (start + timedelta(days=idx)).isoformat(),
            **batch, 'temperature_max': 34.0, 'temperature_unit': '°C',
            'temperature_min': 25.0,
            'temperature_mean': 29.5,
            'humidity': 66.0,
            'wind_speed': 2.5,
            'condition': '晴',
            'sunrise': '05:28',
            'sunset': '19:10',
            'data_source': 'QWeather',
            'is_mock': False,
        }
        for idx in range(7)
    ]

    class FakeForecastService:
        def generate_7day_forecast(self, days, start_date=None, context=None):
            assert context == {'forecast_meta': dict(meta, from_cache=False)}
            return [
                {
                    'date': d['date'],
                    'probability_high_visits': 14.0,
                    'composite_exposure': {'score': 48.0, 'level': '中'},
                }
                for d in days
            ], {
                'recommendations': [],
                'role_action_cards': {'elder': [{'title': '早晚开窗通风'}]},
                'claim_ceiling': '全县汇总口径',
            }

    captured = {}

    def fake_render(template_name, **kwargs):
        captured['template'] = template_name
        captured.update(kwargs)
        return 'dash-ok'

    monkeypatch.setattr('services.user.dashboard_service.get_weather_with_cache', lambda _loc: (live_no_aqi, False))
    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda _loc, days=7: (qweather_days[:days], False, meta),
    )
    monkeypatch.setattr('services.user.dashboard_service.get_forecast_service', lambda: FakeForecastService())
    monkeypatch.setattr('services.user.dashboard_service.render_template', fake_render)

    resp = authenticated_client.get('/dashboard')
    assert resp.status_code == 200
    assert captured['template'] == 'user_dashboard.html'
    assert len(captured['forecast_days']) == 7
    assert all(day['risk_available'] is True for day in captured['forecast_days'])
    assert all(day['probability_high_visits'] is None for day in captured['forecast_days'])
    assert 'AQI' in (captured['air_quality_forecast_note'] or '')
    assert captured['sunrise'] == '05:28'
    assert captured['sunset'] == '19:10'
    assert captured['outdoor_window'] is not None
    assert captured['role_action_cards'] == {'elder': [{'title': '早晚开窗通风'}]}
    assert any(item['medicine_name'] == '氨氯地平' for item in captured['reminders'])

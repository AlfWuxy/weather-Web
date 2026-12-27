# -*- coding: utf-8 -*-
"""天气兜底与行动同步 fail-closed 回归测试。"""

import json
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from core.db_models import CommunityDaily, DailyStatus, Pair, User, WeatherData
from core.extensions import db
from core.security import hash_short_code
from core.time_utils import utcnow
from services.pipelines import sync_weather_data as pipeline


VALID_QWEATHER = {
    'temperature': 38.0,
    'temperature_max': 40.0,
    'temperature_min': 29.0,
    'humidity': 70.0,
    'pressure': 1002.0,
    'weather_condition': '晴',
    'wind_speed': 2.0,
    'pm25': 20,
    'aqi': 45,
    'is_mock': False,
    'data_source': 'QWeather',
}


class _Response:
    def __init__(self, status_code, payload=None, json_error=None):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error
        self.text = 'upstream response'

    def json(self):
        if self._json_error:
            raise self._json_error
        return self._payload


class _PipelineWeatherService:
    def __init__(self, payload):
        self.payload = payload

    def get_current_weather(self, _location):
        return dict(self.payload) if isinstance(self.payload, dict) else self.payload


def _install_pipeline_weather(monkeypatch, pipeline, payload):
    monkeypatch.setattr(
        pipeline,
        'WeatherService',
        lambda: _PipelineWeatherService(payload),
    )


@pytest.fixture
def owner(db_session):
    """为每个管线用例准备一个仅用于关联配对的照护人。"""
    caregiver = User(username='weather-sync-caregiver', role='caregiver', password_hash='unused')
    db_session.add(caregiver)
    db_session.flush()
    return caregiver


def _create_pair(db_session, owner, code, status='active', community='同步测试社区'):
    pair = Pair(
        caregiver_id=owner.id,
        community_code=community,
        elder_code=f'elder-{code}',
        short_code=code,
        short_code_hash=hash_short_code(code),
        status=status,
        created_at=utcnow(),
        last_active_at=utcnow(),
    )
    db_session.add(pair)
    db_session.flush()
    return pair


@pytest.mark.parametrize(
    'response',
    [
        _Response(503, {'code': '503'}),
        _Response(200, json_error=ValueError('invalid json')),
        _Response(200, {'code': '401'}),
        _Response(200, {'code': '200', 'now': {'temp': '30', 'humidity': True}}),
    ],
    ids=['http-error', 'invalid-json', 'business-error', 'boolean-humidity'],
)
def test_qweather_failures_try_openmeteo_before_mock(monkeypatch, response):
    """和风请求失败或实况无效时先尝试 Open-Meteo。"""
    from services import weather_service as weather_module

    service = weather_module.WeatherService()
    service.qweather_key = 'test-key'
    service.api_base_url = 'https://qweather.invalid'
    fallback = {
        'temperature': 31.0,
        'temperature_max': 34.0,
        'temperature_min': 25.0,
        'humidity': 65.0,
        'is_mock': False,
        'data_source': 'Open-Meteo',
    }
    fallback_calls = []

    monkeypatch.setattr(weather_module.requests, 'get', lambda *_args, **_kwargs: response)
    monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
    monkeypatch.setattr(
        service,
        '_get_openmeteo_weather',
        lambda city: fallback_calls.append(city) or fallback,
    )
    monkeypatch.setattr(
        service,
        '_get_mock_weather',
        lambda: pytest.fail('Open-Meteo 成功时不应进入 Mock'),
    )

    result = service.get_current_weather('都昌')

    assert result == fallback
    assert fallback_calls == ['都昌']


def test_qweather_and_openmeteo_failure_then_use_mock(monkeypatch):
    """两个真实 API 都失败后才允许返回 Mock。"""
    from services import weather_service as weather_module

    service = weather_module.WeatherService()
    service.qweather_key = 'test-key'
    service.api_base_url = 'https://qweather.invalid'
    mock_weather = {'is_mock': True, 'data_source': 'Mock'}

    monkeypatch.setattr(
        weather_module.requests,
        'get',
        lambda *_args, **_kwargs: _Response(502, {'code': '502'}),
    )
    monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
    monkeypatch.setattr(service, '_get_openmeteo_weather', lambda _city: None)
    monkeypatch.setattr(service, '_get_mock_weather', lambda: mock_weather)

    assert service.get_current_weather('都昌') == mock_weather


def test_qweather_budget_guard_blocks_http_and_uses_fallback(monkeypatch):
    """月度保护触发后不得再发和风请求。"""
    from services import weather_service as weather_module

    service = weather_module.WeatherService()
    service.qweather_key = 'test-key'
    service.api_base_url = 'https://qweather.invalid'
    fallback = {'is_mock': False, 'data_source': 'Open-Meteo'}

    monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: False)
    monkeypatch.setattr(
        weather_module.requests,
        'get',
        lambda *_args, **_kwargs: pytest.fail('预算保护后不应发送和风请求'),
    )
    monkeypatch.setattr(service, '_get_openmeteo_weather', lambda _city: fallback)

    assert service.get_current_weather('都昌') == fallback


def test_qweather_air_quality_v1_uses_origin_and_lat_lon(monkeypatch):
    """空气质量 v1 应去掉 /v7，并按纬度、经度顺序请求。"""
    from services import weather_service as weather_module

    service = weather_module.WeatherService()
    service.qweather_key = 'test-key'
    service.api_base_url = 'https://api.qweather.invalid/v7'
    service.canonical_location = '116.20,29.27'
    calls = []
    reserved_endpoints = []

    weather_response = _Response(200, {
        'code': '200',
        'now': {
            'temp': '30',
            'humidity': '70',
            'pressure': '1005',
            'text': '晴',
            'windSpeed': '3',
            'feelsLike': '33',
        },
    })
    air_response = _Response(200, {
        'indexes': [
            {'code': 'cn-mee-1h', 'aqi': 99, 'category': '良'},
            {'code': 'qaqi', 'aqi': 2.4, 'category': 'Good'},
            {'code': 'cn-mee', 'aqi': 83, 'category': '良'},
        ],
        'pollutants': [
            {'code': 'pm2p5', 'concentration': {'value': 27.5, 'unit': 'μg/m3'}},
        ],
    })

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return weather_response if len(calls) == 1 else air_response

    monkeypatch.setattr(weather_module.requests, 'get', fake_get)
    monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
    monkeypatch.setattr(
        weather_module,
        'reserve_qweather_request',
        lambda endpoint: reserved_endpoints.append(endpoint) or True,
    )
    monkeypatch.setattr(
        service,
        '_resolve_qweather_current_temperature_range',
        lambda _location: (34.0, 25.0, 'daily', 'high'),
    )

    result = service.get_current_weather('牛家垄周村')

    assert result['aqi'] == 83
    assert result['pm25'] == 27.5
    assert result['air_quality'] == '良'
    assert calls[0][0] == 'https://api.qweather.invalid/v7/weather/now'
    assert calls[1][0] == 'https://api.qweather.invalid/airquality/v1/current/29.27/116.20'
    assert calls[1][1]['params'] == {'lang': 'zh'}
    assert calls[1][1]['headers'] == {'X-QW-Api-Key': 'test-key'}
    assert reserved_endpoints == ['weather_now', 'airquality_v1_current']


def test_qweather_air_quality_failure_keeps_weather_available(monkeypatch):
    """空气质量失败时，已成功取得的天气实况仍应返回。"""
    from services import weather_service as weather_module

    service = weather_module.WeatherService()
    service.qweather_key = 'test-key'
    service.api_base_url = 'https://api.qweather.invalid/v7'
    service.canonical_location = '116.20,29.27'
    responses = iter([
        _Response(200, {
            'code': '200',
            'now': {'temp': '30', 'humidity': '70', 'text': '晴'},
        }),
        _Response(403, {}),
    ])

    monkeypatch.setattr(weather_module.requests, 'get', lambda *_args, **_kwargs: next(responses))
    monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
    monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: True)
    monkeypatch.setattr(
        service,
        '_resolve_qweather_current_temperature_range',
        lambda _location: (34.0, 25.0, 'daily', 'high'),
    )
    monkeypatch.setattr(
        service,
        '_get_fallback_weather',
        lambda *_args: pytest.fail('空气质量失败不应让天气实况降级'),
    )

    result = service.get_current_weather('都昌')

    assert result['data_source'] == 'QWeather'
    assert result['temperature'] == 30.0
    assert result['aqi'] is None
    assert result['pm25'] is None


def test_qweather_air_quality_does_not_use_generic_qaqi(monkeypatch):
    """通用 QAQI 的量纲不得进入本地 0-500 AQI 健康阈值。"""
    from services import weather_service as weather_module

    service = weather_module.WeatherService()
    service.qweather_key = 'test-key'
    service.api_base_url = 'https://api.qweather.invalid/v7'
    response = _Response(200, {
        'indexes': [{'code': 'qaqi', 'aqi': 2.1, 'category': 'Good'}],
        'pollutants': [
            {'code': 'pm2p5', 'concentration': {'value': 18, 'unit': 'μg/m3'}},
        ],
    })

    monkeypatch.setattr(weather_module.requests, 'get', lambda *_args, **_kwargs: response)
    monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
    monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: True)

    result = service._get_qweather_air_quality('116.20,29.27')

    assert result == {'pm25': 18.0}


def test_qweather_air_quality_budget_guard_skips_http(monkeypatch):
    """空气质量预算被阻断后，不得继续发送 HTTP 请求。"""
    from services import weather_service as weather_module

    service = weather_module.WeatherService()
    service.qweather_key = 'test-key'
    service.api_base_url = 'https://api.qweather.invalid/v7'

    monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: False)
    monkeypatch.setattr(
        weather_module.requests,
        'get',
        lambda *_args, **_kwargs: pytest.fail('预算阻断后不应发送空气质量请求'),
    )

    assert service._get_qweather_air_quality('116.20,29.27') == {}


@pytest.mark.parametrize(
    'response',
    [
        _Response(200, json_error=ValueError('invalid json')),
        _Response(200, {'indexes': None, 'pollutants': None}),
        _Response(200, {
            'indexes': [{'code': 'cn-mee', 'aqi': float('inf'), 'category': ''}],
            'pollutants': [
                {'code': 'pm2p5', 'concentration': {'value': float('nan')}},
            ],
        }),
    ],
    ids=['invalid-json', 'empty-lists', 'non-finite-values'],
)
def test_qweather_air_quality_invalid_payload_stays_unknown(monkeypatch, response):
    """无效空气质量响应应保持未知，不能伪装为零值。"""
    from services import weather_service as weather_module

    service = weather_module.WeatherService()
    service.qweather_key = 'test-key'
    service.api_base_url = 'https://api.qweather.invalid/v7'

    monkeypatch.setattr(weather_module.requests, 'get', lambda *_args, **_kwargs: response)
    monkeypatch.setattr(weather_module, '_record_external_api_timing', lambda *_args: None)
    monkeypatch.setattr(weather_module, 'reserve_qweather_request', lambda _endpoint: True)

    assert service._get_qweather_air_quality('116.20,29.27') == {}


@pytest.mark.parametrize(('operation', 'arguments'), [
    (pipeline.sync_daily_weather, {'target_date': ''}),
    (pipeline.sync_daily_weather, {'target_date': pipeline.pd.NaT}),
    (pipeline.sync_action_daily, {'target_date': '2026-02-30'}),
    (pipeline.backfill_weather_from_csv, {'start_date': 'synthetic-invalid'}),
    (pipeline.backfill_weather_from_csv, {'end_date': ''}),
    (pipeline.backfill_weather_from_csv, {'start_date': '2026-7-12', 'end_date': '2026-7-11'}),
])
def test_invalid_sync_dates_stop_before_app_start(monkeypatch, operation, arguments):
    monkeypatch.setattr(pipeline, '_pipeline_app', lambda *_: pytest.fail('错误日期触发了应用初始化'))
    with pytest.raises(ValueError, match='日期') as exc:
        operation(**arguments)
    assert all(str(value) not in str(exc.value) for value in arguments.values() if str(value))


@pytest.mark.parametrize('options', [
    ['--date', 'synthetic-private-date'],
    ['--date', 'synthetic-private-date', '--date', '2026-7-11'],
    ['--start-date', '2026-02-30'],
    ['--end-date', ''],
    ['--start-date', '2026-7-12', '--end-date', '2026-7-11'],
])
def test_combined_sync_rejects_bad_dates_before_first_task(monkeypatch, capsys, options):
    monkeypatch.setattr(pipeline, '_pipeline_app', lambda *_: pytest.fail('组合命令已开始执行'))
    monkeypatch.setattr(sys, 'argv', ['sync_weather_data', '--backfill', '--daily', '--action-daily', *options])
    with pytest.raises(SystemExit) as exc:
        pipeline.main()
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert options[0] in output.err.splitlines()[-1]
    assert all(value not in output.err for value in options[1::2] if value)


def test_combined_sync_uses_last_valid_dates(monkeypatch):
    backfill, daily = Mock(), Mock()
    monkeypatch.setattr(pipeline, '_pipeline_app', Mock())
    monkeypatch.setattr(pipeline, 'backfill_weather_from_csv', backfill)
    monkeypatch.setattr(pipeline, 'sync_daily_weather', daily)
    monkeypatch.setattr(sys, 'argv', [
        'sync_weather_data', '--backfill', '--daily', '--date', '2026-7-10', '--date', '2026-7-11',
        '--start-date', '2026-7-13', '--end-date', '2026-7-12', '--start-date', '2026-7-11',
    ])
    pipeline.main()
    assert daily.call_args.kwargs['target_date'] == date(2026, 7, 11)
    assert backfill.call_args.kwargs['start_date'] == date(2026, 7, 11)
    assert backfill.call_args.kwargs['end_date'] == date(2026, 7, 12)


def test_sync_date_inputs_keep_requested_calendar_day(app, db_session, monkeypatch):
    _install_pipeline_weather(monkeypatch, pipeline, VALID_QWEATHER)
    for supplied, expected in (
        (datetime(2024, 2, 29, 18, 30), date(2024, 2, 29)),
        ('2099-7-1', date(2099, 7, 1)),
    ):
        assert pipeline.sync_daily_weather(supplied, '日期测试社区', app=app)['date'] == expected
        assert pipeline.sync_action_daily(supplied, '日期测试社区', app=app)['date'] == expected
    assert {row.date for row in WeatherData.query.all()} == {date(2024, 2, 29), date(2099, 7, 1)}


def test_omitted_sync_date_uses_application_local_day(app, monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.side_effect = datetime(2026, 7, 11, 18, tzinfo=timezone.utc).astimezone
    monkeypatch.setattr('core.time_utils.datetime', clock)
    # 同一时刻，默认时区已是 12 日，应用配置的 UTC 仍是 11 日。
    monkeypatch.setitem(app.config, 'APP_TIMEZONE', 'UTC')
    _install_pipeline_weather(monkeypatch, pipeline, {})
    with app.app_context():
        db.create_all()
    assert pipeline.sync_daily_weather(app=app)['date'] == date(2026, 7, 11)
    assert pipeline.sync_action_daily(app=app)['date'] == date(2026, 7, 11)


def test_combined_sync_keeps_one_day_across_midnight(app, db_session, owner, monkeypatch):
    first, second = date(2026, 7, 11), date(2026, 7, 12)
    clock = Mock(side_effect=[first, second])
    monkeypatch.setattr(pipeline, 'today_local', clock)
    monkeypatch.setattr('core.app.create_app', lambda **_: app)
    _install_pipeline_weather(monkeypatch, pipeline, VALID_QWEATHER)
    community = '跨日测试社区'
    _create_pair(db_session, owner, '92000998', community=community)
    db_session.commit()
    monkeypatch.setattr(sys, 'argv', [
        'sync_weather_data', '--daily', '--action-daily', '--location', community, '--community', community,
    ])

    pipeline.main()

    clock.assert_called_once_with()
    assert WeatherData.query.one().date == first
    assert DailyStatus.query.one().status_date == first
    assert CommunityDaily.query.one().date == first


@pytest.mark.parametrize(('values', 'bounds'), [
    ([None, None], {'start_date': '2026-07-11'}),
    ([None, None], {'end_date': '2026-07-12'}),
    ([], {'start_date': '2026-07-11', 'end_date': '2026-07-12'}),
    (['2026-07-10'], {'start_date': '2026-07-11'}),
])
def test_empty_csv_window_does_not_touch_database(app, tmp_path, monkeypatch, values, bounds):
    source = tmp_path / 'observations.csv'
    pipeline.pd.DataFrame(
        [[value, 28, 30, 26, 75, 2] for value in values], columns=list(pipeline.CSV_RENAME_MAP),
    ).to_csv(source, index=False)
    monkeypatch.setattr(db.session, 'commit', lambda: pytest.fail('无有效观测时不应提交'))
    with app.app_context():
        engine = db.engine
    query = Mock()
    event.listen(engine, 'before_cursor_execute', query)
    try:
        result = pipeline.backfill_weather_from_csv(source, location='合成站', overwrite=True, app=app, **bounds)
    finally:
        event.remove(engine, 'before_cursor_execute', query)
    query.assert_not_called()
    assert result == {'location': '合成站', 'rows': 0, 'created': 0, 'updated': 0, 'skipped': 0}


def test_csv_date_bounds_include_both_endpoints(app, db_session, monkeypatch):
    frame = pipeline.pd.DataFrame(
        [[f'2026-07-{day}', 28, 30, 26, 75, 2] for day in range(10, 14)],
        columns=list(pipeline.CSV_RENAME_MAP),
    )
    monkeypatch.setattr(pipeline, 'DEFAULT_CSV_PATH', Mock(exists=lambda: True))
    monkeypatch.setattr(pipeline.pd, 'read_csv', lambda _: frame.copy())
    result = pipeline.backfill_weather_from_csv(start_date='2026-7-11', end_date=datetime(2026, 7, 12, 9), app=app)
    assert result['created'] == result['rows'] == 2
    assert {row.date for row in WeatherData.query.all()} == {date(2026, 7, 11), date(2026, 7, 12)}


@pytest.mark.parametrize(
    ('payload', 'reason'),
    [
        ({**VALID_QWEATHER, 'is_mock': True, 'data_source': 'Mock'}, 'mock_weather'),
        ({**VALID_QWEATHER, 'data_source': 'Open-Meteo'}, 'untrusted_weather_source'),
        ({**VALID_QWEATHER, 'temperature_max': None}, 'incomplete_weather'),
        ({**VALID_QWEATHER, 'temperature': 10**400}, 'incomplete_weather'),
        ({**VALID_QWEATHER, 'humidity': False}, 'incomplete_weather'),
    ],
    ids=['mock', 'openmeteo', 'incomplete-qweather', 'overflow', 'boolean'],
)
def test_sync_daily_weather_rejects_untrusted_action_inputs(
    app,
    db_session,
    monkeypatch,
    payload,
    reason,
):
    """日天气同步不能把兜底或不完整数据写成可信天气。"""
    _install_pipeline_weather(monkeypatch, pipeline, payload)
    target_date = date(2026, 7, 10)

    result = pipeline.sync_daily_weather(
        target_date=target_date,
        location='同步测试社区',
        app=app,
    )

    assert result['updated'] is False
    assert result['skipped'] is True
    assert result['reason'] == reason
    assert WeatherData.query.filter_by(
        date=target_date,
        location='同步测试社区',
    ).count() == 0


@pytest.mark.parametrize('humidity', [70.0, 0, '0'])
def test_sync_daily_weather_writes_complete_qweather(
    app,
    db_session,
    monkeypatch,
    humidity,
):
    """字段完整的真实和风天气仍能正常写入。"""
    _install_pipeline_weather(monkeypatch, pipeline, {**VALID_QWEATHER, 'humidity': humidity})
    target_date = date(2026, 7, 11)

    result = pipeline.sync_daily_weather(
        target_date=target_date,
        location='同步测试社区',
        app=app,
    )

    assert result['updated'] is True
    assert result['skipped'] is False
    assert result['weather_source'] == 'QWeather'
    record = WeatherData.query.filter_by(
        date=target_date,
        location='同步测试社区',
    ).one()
    assert record.temperature_max == 40.0
    assert record.temperature_min == 29.0
    assert record.humidity == float(humidity)


@pytest.mark.parametrize(
    ('payload', 'reason'),
    [
        ({**VALID_QWEATHER, 'is_mock': True, 'data_source': 'Mock'}, 'mock_weather'),
        ({**VALID_QWEATHER, 'data_source': 'Open-Meteo'}, 'untrusted_weather_source'),
        ({**VALID_QWEATHER, 'humidity': None}, 'incomplete_weather'),
        ({**VALID_QWEATHER, 'temperature_min': True}, 'incomplete_weather'),
    ],
    ids=['mock', 'openmeteo', 'incomplete-qweather', 'boolean'],
)
def test_sync_action_daily_skips_untrusted_weather_without_writes(
    app,
    db_session,
    owner,
    monkeypatch,
    payload,
    reason,
):
    """行动同步遇到非可信天气时不得落天气、风险或社区聚合。"""
    _create_pair(db_session, owner, f'91{len(reason):06d}')
    db_session.commit()

    _install_pipeline_weather(monkeypatch, pipeline, payload)
    monkeypatch.setattr(
        'services.care_guidance.get_consecutive_hot_days',
        lambda *_args, **_kwargs: pytest.fail('非可信天气不应进入连续高温计算'),
    )
    target_date = date(2026, 7, 12)

    result = pipeline.sync_action_daily(target_date=target_date, app=app)

    skipped = result['skipped_communities']['同步测试社区']
    assert result['updated'] == 0
    assert result['processed_communities'] == 0
    assert result['reason'] == 'weather_unavailable_for_all_communities'
    assert skipped['reason'] == reason
    assert WeatherData.query.filter_by(date=target_date).count() == 0
    assert DailyStatus.query.filter_by(status_date=target_date).count() == 0
    assert CommunityDaily.query.filter_by(date=target_date).count() == 0


@pytest.mark.parametrize('level', ['unknown', None, ['low'], {'risk': 'low'}])
def test_unknown_heat_level_cannot_publish_a_low_risk_plan(app, db_session, owner, monkeypatch, level):
    """天气可信但等级无法识别时，不应默认按低风险提示或写入。"""
    from services import care_guidance

    _create_pair(db_session, owner, '91711405')
    db_session.commit()
    _install_pipeline_weather(monkeypatch, pipeline, VALID_QWEATHER)
    monkeypatch.setattr(care_guidance, 'get_consecutive_hot_days', lambda *_a, **_k: 1)
    monkeypatch.setattr(
        care_guidance.HeatActionService, 'calculate_heat_risk',
        lambda *_a, **_k: {'risk_level': level, 'risk_score': 0},
    )
    assert care_guidance.assess_heat_weather('同步测试社区', VALID_QWEATHER) == (None, None)
    assert care_guidance.action_plan(None) == []
    result = pipeline.sync_action_daily(target_date=date(2026, 7, 12), app=app)
    assert result['skipped_communities']['同步测试社区']['reason'] == 'risk_unavailable'
    assert result['processed_communities'] == 0
    assert DailyStatus.query.count() == 0
    assert CommunityDaily.query.count() == 0


def test_sync_action_daily_aggregates_active_pairs_and_backup_escalation(
    app,
    db_session,
    owner,
    monkeypatch,
):
    """聚合只统计 active Pair，并把 backup 计入升级链。"""
    active_backup = _create_pair(db_session, owner, '92000001')
    active_caregiver = _create_pair(db_session, owner, '92000002')
    inactive_emergency = _create_pair(
        db_session,
        owner,
        '92000003',
        status='inactive',
    )
    target_date = date(2026, 7, 13)
    db_session.add_all([
        DailyStatus(
            pair_id=active_backup.id,
            status_date=target_date,
            community_code='同步测试社区',
            confirmed_at=utcnow(),
            help_flag=False,
            relay_stage='backup',
        ),
        DailyStatus(
            pair_id=active_caregiver.id,
            status_date=target_date,
            community_code='同步测试社区',
            confirmed_at=None,
            help_flag=True,
            relay_stage='caregiver',
        ),
        DailyStatus(
            pair_id=inactive_emergency.id,
            status_date=target_date,
            community_code='同步测试社区',
            risk_level='极高',
            confirmed_at=utcnow(),
            help_flag=True,
            relay_stage='emergency',
        ),
    ])
    db_session.commit()

    _install_pipeline_weather(monkeypatch, pipeline, VALID_QWEATHER)
    def historical_streak(location, target_date=None, today_max=None):
        assert target_date == status_day and location == '同步测试社区'
        return 3

    status_day = target_date
    monkeypatch.setattr('services.care_guidance.get_consecutive_hot_days', historical_streak)

    result = pipeline.sync_action_daily(target_date=target_date, app=app)

    assert result['updated'] == 2
    assert result['processed_communities'] == 1
    assert result['skipped'] is False
    record = CommunityDaily.query.filter_by(
        community_code='同步测试社区',
        date=target_date,
    ).one()
    assert record.total_people == 2
    assert record.confirm_rate == 0.5
    assert record.escalation_rate == 0.5
    assert sum(json.loads(record.risk_distribution).values()) == 2
    assert record.outreach_summary == '1 组有求助记录。1 组标为需要跟进。请先核对联系情况。'


@pytest.mark.parametrize(('size', 'max_reads'), [(4, 2), (1001, 4)])
def test_sync_action_daily_bounds_status_reads(
    app, db_session, owner, monkeypatch, size, max_reads,
):
    db_session.add_all([
        Pair(caregiver_id=owner.id, community_code='批量社区', elder_code=f'batch-{i}', short_code=f'{i:08d}')
        for i in range(size)
    ])
    db_session.commit()
    _install_pipeline_weather(monkeypatch, pipeline, VALID_QWEATHER)

    statements = []

    def record_sql(_conn, cursor, statement, parameters, _context, executemany):
        if 'daily_status' in statement.lower():
            verb = statement.split(maxsplit=1)[0].upper()
            binds = len(parameters[0]) if executemany else len(parameters)
            statements.append((verb, cursor.rowcount, binds))

    engine = db.engine
    event.listen(engine, 'after_cursor_execute', record_sql)
    try:
        for overwrite, expected_inserts, updated in ((False, size, size), (False, 0, 0), (True, 0, size)):
            statements.clear()
            result = pipeline.sync_action_daily(date(2026, 7, 14), '批量社区', overwrite=overwrite, app=app)
            assert result['updated'] == updated
            # 含社区汇总的读取、按批发出的写语句，以及真正写入的行数分别计量。
            assert 0 < sum(verb == 'SELECT' for verb, _, _ in statements) <= max_reads
            assert sum(verb == 'UPDATE' for verb, _, _ in statements) <= max_reads - 1
            assert sum(verb == 'INSERT' for verb, _, _ in statements) <= max_reads - 1
            assert sum(rows for verb, rows, _ in statements if verb == 'INSERT') == expected_inserts
            assert sum(rows for verb, rows, _ in statements if verb == 'UPDATE') == 0
            if not expected_inserts:
                assert all(verb == 'SELECT' for verb, _, _ in statements)
            assert max(binds for _, _, binds in statements) <= 999
    finally:
        event.remove(engine, 'after_cursor_execute', record_sql)


@pytest.mark.parametrize(('scope', 'overwrite', 'expected_calls', 'updated'), [
    (None, False, ['新社区', '缺测社区'], 3),
    ('新社区', True, ['新社区'], 5),
])
def test_sync_action_daily_preserves_registered_community(
    app, db_session, owner, monkeypatch, scope, overwrite, expected_calls, updated,
):
    day = date(2026, 7, 14)
    previous = date(2026, 7, 13)
    moved = _create_pair(db_session, owner, '93000001', community='新社区').id
    blank = _create_pair(db_session, owner, '93000002', community='新社区').id
    fresh = _create_pair(db_session, owner, '93000003', community='新社区').id
    unavailable = _create_pair(db_session, owner, '93000004', community='缺测社区').id
    empty = _create_pair(db_session, owner, '93000005', community='新社区').id
    spaces = _create_pair(db_session, owner, '93000006', community='新社区').id
    db_session.add_all([
        DailyStatus(pair_id=moved, status_date=day, community_code='旧社区', risk_level='低风险', help_flag=True),
        DailyStatus(pair_id=blank, status_date=day, community_code='新社区'),
        DailyStatus(pair_id=fresh, status_date=previous, community_code='新社区', risk_level='低风险'),
        DailyStatus(pair_id=unavailable, status_date=day, community_code='缺测社区', risk_level='低风险'),
        DailyStatus(pair_id=empty, status_date=day, community_code='新社区', risk_level=''),
        DailyStatus(pair_id=spaces, status_date=day, community_code='新社区', risk_level=' '),
    ])
    db_session.commit()

    calls = []
    loaded = set()

    def weather(_self, community):
        calls.append(community)
        return VALID_QWEATHER if community == '新社区' else {}

    def record_load(status, _context):
        loaded.add((status.pair_id, status.status_date))

    monkeypatch.setattr(pipeline.WeatherService, 'get_current_weather', weather)
    monkeypatch.setattr(pipeline, 'assess_heat_weather', lambda *args, **kwargs: ({}, '高风险'))
    event.listen(DailyStatus, 'load', record_load)
    try:
        result = pipeline.sync_action_daily(day, scope, overwrite=overwrite, app=app)
    finally:
        event.remove(DailyStatus, 'load', record_load)

    assert sorted(calls) == sorted(expected_calls)
    assert result['updated'] == updated
    assert result['processed_communities'] == 1
    assert set(result['skipped_communities']) == set(expected_calls) - {'新社区'}
    assert (fresh, day) in loaded
    assert (unavailable, day) not in loaded
    assert (fresh, previous) not in loaded
    rows = {row.pair_id: row for row in DailyStatus.query.filter_by(status_date=day)}
    assert rows[moved].community_code == '旧社区' and rows[moved].help_flag
    assert rows[moved].risk_level == ('高风险' if overwrite else '低风险')
    assert rows[blank].risk_level == rows[fresh].risk_level == '高风险'
    assert rows[empty].risk_level == '高风险'
    assert rows[spaces].risk_level == ('高风险' if overwrite else ' ')
    assert rows[unavailable].risk_level == '低风险'
    summary = CommunityDaily.query.one()
    assert summary.total_people == 5
    assert sum(json.loads(summary.risk_distribution).values()) == 3 + int(overwrite)


@pytest.mark.parametrize('concurrent_change', ['insert', 'fill', 'insert_empty_after_partial_batch'])
def test_sync_action_daily_keeps_concurrent_care_risk(
    app, db_session, owner, monkeypatch, concurrent_change,
):
    day, community = date(2026, 7, 15), '并发社区'
    first = _create_pair(db_session, owner, '94000001', community=community).id
    mixed = concurrent_change == 'insert_empty_after_partial_batch'
    if mixed:
        # 先插入的另一对会随冲突的 SAVEPOINT 撤销，随后应只计一次。
        extra = _create_pair(db_session, owner, '94000003', community=community).id
    second = _create_pair(db_session, owner, '94000002', community=community).id
    db_session.add(DailyStatus(pair_id=first, status_date=day, community_code=community, risk_level='低风险'))
    if concurrent_change == 'fill':
        db_session.add(DailyStatus(pair_id=second, status_date=day, community_code='登记社区'))
    # 同一实况再次运行时，天气记录没有变化；照护端可以在日报写入前独立提交。
    pipeline.write_daily_observation(community, day, VALID_QWEATHER)
    db_session.commit()
    _install_pipeline_weather(monkeypatch, pipeline, VALID_QWEATHER)
    monkeypatch.setattr(pipeline, 'assess_heat_weather', lambda *args, **kwargs: ({}, '高风险'))
    engine = db.engine
    committed = []

    def care_commit():
        if committed:
            return
        connection = sqlite3.connect(engine.url.database, timeout=0.5)
        try:
            if concurrent_change != 'fill':
                connection.execute(
                    'INSERT INTO daily_status (pair_id,status_date,community_code,risk_level,help_flag) '
                    'VALUES (?, ?, ?, ?, ?)', (second, day.isoformat(), '登记社区', '' if mixed else '低风险', 1),
                )
            else:
                connection.execute(
                    'UPDATE daily_status SET risk_level=?, help_flag=1 WHERE pair_id=? AND status_date=?',
                    ('低风险', second, day.isoformat()),
                )
            connection.commit()
            committed.append(second)
        finally:
            connection.close()

    def after_first_read(status, _context):
        if status.pair_id == first:
            care_commit()

    def before_status_write(_conn, _cursor, statement, *_):
        if statement.lstrip().lower().startswith(('insert into daily_status', 'update daily_status')):
            care_commit()

    event.listen(DailyStatus, 'load', after_first_read)
    event.listen(engine, 'before_cursor_execute', before_status_write)
    try:
        result = pipeline.sync_action_daily(day, community, app=app)
    finally:
        event.remove(engine, 'before_cursor_execute', before_status_write)
        event.remove(DailyStatus, 'load', after_first_read)

    assert committed == [second]
    assert result['updated'] == (2 if mixed else 0)
    row = DailyStatus.query.filter_by(pair_id=second, status_date=day).one()
    assert (row.risk_level, row.community_code, row.help_flag) == ('高风险' if mixed else '低风险', '登记社区', True)
    if mixed:
        assert DailyStatus.query.filter_by(pair_id=extra, status_date=day).one().risk_level == '高风险'
    assert CommunityDaily.query.one().total_people == (3 if mixed else 2)


@pytest.mark.parametrize(('prior_risk', 'overwrite', 'updated'), [
    ('高风险', False, 0), ('高风险', True, 2), (None, False, 2),
])
def test_weather_fetch_leaves_care_writes_available(
    app, db_session, owner, monkeypatch, prior_risk, overwrite, updated,
):
    day = date(2026, 7, 15)
    pairs = {}
    for i, code in enumerate(('合成甲社区', '合成乙社区')):
        pair = _create_pair(db_session, owner, f'9600000{i}', community=code)
        pairs[code] = pair.id
        db_session.add(DailyStatus(pair_id=pair.id, status_date=day, community_code=code, risk_level=prior_risk))
        pipeline.write_daily_observation(code, day, VALID_QWEATHER)
    db_session.commit()
    db_path = db.engine.url.database
    calls = []

    def weather(_self, code):
        if calls:
            with closing(sqlite3.connect(db_path, timeout=0.2)) as care:
                care.execute('UPDATE daily_status SET help_flag=1 WHERE pair_id=? AND status_date=?',
                             (pairs[code], day.isoformat()))
                care.commit()
        calls.append(code)
        return VALID_QWEATHER

    monkeypatch.setattr(pipeline.WeatherService, 'get_current_weather', weather)
    monkeypatch.setattr(pipeline, 'assess_heat_weather', lambda *args, **kwargs: ({}, '高风险'))
    result = pipeline.sync_action_daily(day, overwrite=overwrite, app=app)

    assert sorted(calls) == sorted(pairs)
    assert result['updated'] == updated
    assert DailyStatus.query.filter_by(pair_id=pairs[calls[1]], status_date=day).one().help_flag


def test_weather_fetch_preserves_a_later_observation_from_another_writer(
    app, db_session, owner, monkeypatch,
):
    day = date(2026, 7, 15)
    initial = dict(VALID_QWEATHER, temperature=25, temperature_max=28, temperature_min=20)
    for i, code in enumerate(('实况甲社区', '实况乙社区')):
        pair = _create_pair(db_session, owner, f'9700000{i}', community=code)
        db_session.add(DailyStatus(pair_id=pair.id, status_date=day, community_code=code, risk_level='低风险'))
        pipeline.write_daily_observation(code, day, initial)
    db_session.commit()
    calls = []

    def weather(_self, code):
        if calls:
            with app.app_context():
                pipeline.write_daily_observation(calls[0], day, VALID_QWEATHER)
                db.session.commit()
        calls.append(code)
        return initial

    monkeypatch.setattr(pipeline.WeatherService, 'get_current_weather', weather)
    result = pipeline.sync_action_daily(day, app=app)

    assert len(set(calls)) == 2
    assert result['updated'] == 0
    row = WeatherData.query.filter_by(location=calls[0], date=day).one()
    assert (row.temperature_max, row.is_extreme, row.extreme_type) == (40.0, True, '高温')


def test_sync_action_daily_rolls_back_prior_batches_on_unrelated_constraint(
    app, db_session, owner, monkeypatch,
):
    day, community = date(2026, 7, 15), '回滚社区'
    for code in ('95000001', '95000002'):
        _create_pair(db_session, owner, code, community=community)
    pipeline.write_daily_observation(community, day, VALID_QWEATHER)
    db_session.connection().exec_driver_sql(
        "CREATE TRIGGER reject_second BEFORE INSERT ON daily_status "
        "WHEN EXISTS (SELECT 1 FROM daily_status) BEGIN SELECT RAISE(ABORT,'second status rejected'); END"
    )
    db_session.commit()
    _install_pipeline_weather(monkeypatch, pipeline, VALID_QWEATHER)
    monkeypatch.setattr('services.pipelines.daily_risks._BATCH_SIZE', 1)

    with pytest.raises(IntegrityError, match='second status rejected'):
        pipeline.sync_action_daily(day, community, app=app)
    assert DailyStatus.query.count() == 0
    assert CommunityDaily.query.count() == 0


@pytest.mark.parametrize('entry', ['daily', 'action', 'cache'])
def test_daily_writers_agree_on_extreme_weather_and_clear_old_labels(
    app, db_session, owner, monkeypatch, entry,
):
    from services.pipelines import sync_weather_cache as cache
    from core.time_utils import today_local

    label, day = app.config['DEFAULT_CITY'], today_local()
    _create_pair(db_session, owner, '92000999', community=label)
    db_session.commit()

    for weather, expected in [
        (VALID_QWEATHER, (True, '高温')),
        ({**VALID_QWEATHER, 'temperature': 24, 'temperature_max': 27, 'temperature_min': 20}, (False, None)),
    ]:
        _install_pipeline_weather(monkeypatch, cache if entry == 'cache' else pipeline, weather)
        if entry == 'daily':
            assert pipeline.sync_daily_weather(day, label, app=app)['updated']
        elif entry == 'action':
            pipeline.sync_action_daily(day, label, overwrite=True, app=app)
        else:
            assert cache.sync_weather_cache([label], app=app)['updated'] == 1
        db_session.expire_all()
        observation = WeatherData.query.filter_by(date=day, location=label).one()
        assert observation.temperature == weather['temperature']
        assert (observation.is_extreme, observation.extreme_type) == expected

"""用合成异常核对工作台和七天预报页的日志、回退及调用顺序。"""
from datetime import date, timedelta
import logging
from unittest.mock import Mock, call

import pytest


START = date(2026, 4, 3)
LOCATION = '11.23456,22.34567'
URL = f'https://weather.invalid/forecast?location={LOCATION}&key=synthetic-page-key'
BODY = 'synthetic-upstream-page-body'
CAUSE = 'synthetic-chained-page-cause'


def _failure(error_type):
    error = error_type(f'{URL} {BODY}')
    error.__cause__ = ValueError(CAUSE)
    return error


def _week(source):
    return [{
        'forecast_date': (START + timedelta(days=offset)).isoformat(),
        'temperature_max': 27 + offset, 'temperature_min': 15 + offset, 'humidity': 60,
        'data_source': source, 'is_mock': False,
    } for offset in range(7)]


def _assert_logs(caplog, logger_name, expected):
    records = [record for record in caplog.records if record.name == logger_name]
    assert [(record.levelno, record.getMessage()) for record in records] == [
        (logging.WARNING, message) for message in expected
    ]
    for record in records:
        assert not (record.exc_info or record.exc_text or record.stack_info)
    for marker in ('weather.invalid', *LOCATION.split(','), 'synthetic-page-key', BODY, CAUSE):
        assert marker not in caplog.text


@pytest.mark.parametrize('backup_available', [True, False], ids=['backup-works', 'backup-fails'])
def test_workbench_failure_logs_and_fallback(app, db_session, monkeypatch, caplog, backup_available):
    from core import weather
    from services import heat_risk_workbench_forecast as workbench

    app.config['DEMO_MODE'] = False
    monkeypatch.setattr(workbench, 'today_local', lambda: START)
    calls = Mock()
    calls.primary.side_effect = _failure(ConnectionError)
    days = _week('Open-Meteo')
    if backup_available:
        calls.backup.return_value = days
        expected = days, 'fallback', 'Open-Meteo（备用预报）', '主预报暂不可用，使用 Open-Meteo 备用预报供巡访参考'
    else:
        calls.backup.side_effect = _failure(TimeoutError)
        expected = [], 'unavailable', '预报暂不可用', '风险暂不可判定；地图仅供静态参考'
    monkeypatch.setattr(weather, 'get_qweather_forecast_with_cache', calls.primary)
    monkeypatch.setattr(workbench, '_fetch_openmeteo', calls.backup)

    # 第二次读取覆盖备用源的成功缓存与失败冷却。
    for _ in range(2):
        assert workbench.get_workbench_forecast(LOCATION) == expected
    primary = call.primary(LOCATION, days=7)
    assert calls.mock_calls == [primary, call.backup(LOCATION), primary]
    primary_log = '工作台主预报不可用: ConnectionError'
    expected_logs = [primary_log, primary_log]
    if not backup_available:
        expected_logs.insert(1, '工作台备用预报不可用: TimeoutError')
    _assert_logs(caplog, workbench.logger.name, expected_logs)


def test_forecast_page_keeps_weather_cards_on_model_error(app, client, db_session, monkeypatch, caplog):
    from blueprints import tools
    from core.db_models import User

    user = User(username='forecast-log-user', password_hash='synthetic-unused', role='user')
    db_session.add(user)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True

    days = _week('QWeather')
    calls = Mock()
    calls.forecast.return_value = (days, False, {'source': 'QWeather'})
    calls.current.return_value = ({'data_source': 'QWeather', 'temperature': 16, 'aqi': 0}, False)
    calls.model.generate_7day_forecast.side_effect = _failure(RuntimeError)
    monkeypatch.setattr(tools, 'today_local', lambda: START)
    monkeypatch.setattr(tools, 'get_qweather_forecast_with_cache', calls.forecast)
    monkeypatch.setattr(tools, 'get_weather_with_cache', calls.current)
    monkeypatch.setattr(tools, 'get_forecast_service', lambda: calls.model)

    response = client.get('/forecast-7day', query_string={'location': LOCATION})
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '数据来源：QWeather（和风天气）' in html
    assert html.count('data-risk="unknown"') == 7
    for day in days:
        assert f"{day['temperature_max']}° / {day['temperature_min']}°" in html
    assert BODY not in html and CAUSE not in html
    assert calls.mock_calls == [
        call.forecast(LOCATION, days=7), call.current(LOCATION),
        call.model.generate_7day_forecast(days, start_date=START, context={'aqi': 0.0}),
    ]
    _assert_logs(caplog, app.logger.name, ['7天健康预测生成失败，仅展示和风天气: RuntimeError'])

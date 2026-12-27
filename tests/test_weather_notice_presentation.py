"""公开天气页分别说明天气更新时间、官方预警有效期和当前无法查询的状态。"""
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import SQLAlchemyError

from core.db_models import WeatherAlert
from services.public_weather_presenter import alert_validity_label, beijing_weather_time
from services.user.dashboard_service import _dashboard_alert_card


def test_official_alert_uses_beijing_time_and_preserves_cross_year_boundaries():
    start = datetime(2026, 12, 31, 15, 5)
    end = datetime(2026, 12, 31, 16, 8, tzinfo=timezone.utc)
    label = alert_validity_label(start, end)
    assert label == '预警有效期 2026年12月31日 23:05 至 2027年1月1日 00:08（北京时间）'
    assert beijing_weather_time('2026-12-31T16:08:00Z') == '2027年1月1日 00:08'
    assert beijing_weather_time('2026-12-31T16:08:00') == ''
    assert beijing_weather_time('not-a-time') == ''
    assert beijing_weather_time('9999-12-31T23:55:00Z') == ''
    assert alert_validity_label(None, end) == '预警有效期暂时无法确认'


def test_public_alerts_exclude_ended_future_and_local_threshold_rows(app, db_session, client, monkeypatch):
    current = datetime(2026, 7, 2, 15, 35, tzinfo=timezone.utc)
    monkeypatch.setattr('services.public_weather_presenter.utcnow', lambda: current)
    monkeypatch.setattr('services.public_service.get_bootstrap_payload', lambda: {
        'location': {'name': '都昌县'}, 'risk': {'available': False},
    })
    monkeypatch.setitem(app.config, 'QWEATHER_CANONICAL_LOCATION', 'fixed-county-ref')
    for kind, start, end, source in (
        ('测试有效预警', -1, 1, 'QWeather'),
        ('测试已结束预警', -2, -1, 'QWeather'),
        ('测试未来预警', 1, 2, 'QWeather'),
        ('测试本地提醒', -1, 1, 'AppThreshold'),
    ):
        alert = WeatherAlert(location='fixed-county-ref', alert_type=kind, alert_level='橙色',
                             is_official=True, source=source, alert_date=current,
                             starts_at=current+timedelta(hours=start), ends_at=current+timedelta(hours=end))
        if kind == '测试有效预警':
            dashboard = _dashboard_alert_card(alert, now=current)
        db_session.add(alert)
    db_session.commit()
    body = client.get('/risk').get_data(as_text=True)
    assert '测试有效预警' in body
    assert all(title not in body for title in ('测试已结束预警', '测试未来预警', '测试本地提醒'))
    assert '预警有效期 2026年7月2日 22:35 至 2026年7月3日 00:35（北京时间）' in body
    assert dashboard['validity_label'] in body
    assert 'data-official-until=' in body
    assert 'data-weather-until=' not in body
    assert '风险等级暂不显示' in body


def test_public_alert_query_failure_is_not_described_as_an_empty_result(app, client, db_session, monkeypatch):
    monkeypatch.setattr('services.public_service.get_bootstrap_payload', lambda: {
        'location': {'name': '都昌县'}, 'risk': {'available': False},
    })

    class FailedQuery:
        def filter(self, *_args):
            raise SQLAlchemyError('offline exercise')

    monkeypatch.setattr(WeatherAlert, 'query', FailedQuery())
    body = client.get('/risk').get_data(as_text=True)
    assert '暂时查不到官方预警信息' in body
    assert '暂时没有查到仍在有效期内的官方预警' not in body
    assert 'offline exercise' not in body

from datetime import date, datetime, timezone
from urllib.parse import urlsplit

import pytest
from flask import template_rendered, url_for

from core.db_models import MedicalRecord, WeatherData


def _history_context(client, **filters):
    report = {}

    def capture(sender, template, context, **extra):
        assert template.name == 'analysis_history.html'
        report.update(context)

    with template_rendered.connected_to(capture, client.application):
        response = client.get('/analysis/history', query_string=filters)
    assert response.status_code == 200
    return report


def test_history_counts_temperature_and_humidity_on_their_own_dates(admin_client, db_session):
    location = '合成站甲'
    for day, temperature, humidity in [(12, 5, 60), (10, None, 0), (11, 0, None), (14, 20, 70)]:
        db_session.add(WeatherData(date=date(2025, 1, day), location=location,
                                   temperature=temperature, humidity=humidity))
    # 起始日前及结束日后的 UTC 边界各有一次就诊，区间内的本地第二天为零次。
    for day, hour, minute in [(9, 15, 59), (9, 16, 0), (10, 10, 0), (12, 3, 0), (13, 15, 59), (13, 16, 0)]:
        db_session.add(MedicalRecord(visit_time=datetime(2025, 1, day, hour, minute, tzinfo=timezone.utc),
                                     community=location))
    db_session.commit()

    report = _history_context(admin_client, start_date='2025-01-10', end_date='2025-01-13', community=location)
    assert (report['temp_n'], report['hum_n']) == (2, 2)
    assert report['dates'] == ['2025-01-10', '2025-01-11', '2025-01-12', '2025-01-13']
    assert report['visits'] == [2, 0, 1, 1]
    assert report['temperatures'] == [None, 0, 5, None]
    assert report['humidities'] == [0, None, 60, None]
    assert report['temp_corr'] == pytest.approx(1)
    assert report['hum_corr'] == pytest.approx(-1)
    summary = report['data_summary']
    assert (summary['total_visits'], summary['visit_days'], summary['weather_days'], summary['overlap_days']) == (4, 3, 3, 2)


def test_history_averages_same_day_rows_and_keeps_coverage_for_invalid_days(admin_client, db_session, monkeypatch):
    # 未指定社区且没有县级记录时，实际查询可取到同日多个地点的记录。
    monkeypatch.setitem(admin_client.application.config, 'DEFAULT_CITY', '合成县')
    rows = [
        (2, '甲', 0, None), (1, '甲', None, 20), (4, '甲', float('nan'), float('-inf')),
        (1, '乙', 0, 40), (3, '甲', float('inf'), 50), (1, '丙', 8, None),
        (3, '乙', 6, float('-inf')), (2, '乙', 0, 0)
    ]
    for day, location, temperature, humidity in rows:
        db_session.add(WeatherData(date=date(2025, 2, day), location=location,
                                   temperature=temperature, humidity=humidity))
    for day in (2, 4, 5):
        db_session.add(MedicalRecord(visit_time=datetime(2025, 2, day, 3, tzinfo=timezone.utc)))
    db_session.commit()

    report = _history_context(admin_client, start_date='2025-02-01', end_date='2025-02-05')
    assert report['temperatures'] == [4, 0, 6, None, None]
    assert report['humidities'] == [30, 0, 50, None, None]
    assert (report['temp_n'], report['hum_n']) == (3, 3)
    summary = report['data_summary']
    assert (summary['weather_days'], summary['overlap_days'], summary['total_days']) == (4, 2, 5)
    assert '天气覆盖4/5天' in report['data_notes']


@pytest.mark.parametrize('client_name,destination', [('client', 'public.login'), ('authenticated_client', 'user.user_dashboard')])
@pytest.mark.parametrize('page', ['history', 'heatmap', 'lag', 'community-compare'])
def test_exposure_pages_require_an_admin(request, client_name, destination, page):
    client = request.getfixturevalue(client_name)
    with client.session_transaction() as session:
        session['_csrf_token'] = 'exposure-test-token'
    path = f'/analysis/{page}'
    with client.application.test_request_context():
        expected_path = url_for(destination)
    for response in (client.get(path), client.post(path, data={'csrf_token': 'exposure-test-token'})):
        assert response.status_code == 302
        assert urlsplit(response.location).path == expected_path

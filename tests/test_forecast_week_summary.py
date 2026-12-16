import json
from datetime import date, datetime, timedelta

import pytest

from services import forecast_service


START = date(2026, 7, 6)
GENERATED = datetime(2026, 7, 5, 23, 59, 58)


@pytest.fixture
def service(monkeypatch):
    class Model:
        seasonal_baseline = {}

        def calculate_rr(self, temperature, lag_temperatures=None):
            return 1.0 + abs(temperature - 22.0) / 30.0, {}

        def identify_extreme_weather_events(self, temperature):
            if temperature >= 35:
                return [{'severity': 'extreme', 'description': '合成高温'}]
            if temperature <= 10:
                return [{'severity': 'medium', 'description': '合成低温'}]
            return []

    model = Model()
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: model)
    monkeypatch.setattr(forecast_service, 'today_local', lambda: GENERATED.date())
    monkeypatch.setattr(forecast_service, 'now_local', lambda: GENERATED)
    instance = forecast_service.ForecastService.__new__(forecast_service.ForecastService)
    instance.weather_history = None
    instance.qm_params = {}
    instance.visit_mean = 12.0
    instance.visit_threshold_p90 = 15.0
    instance.max_observed_daily_visits = 25
    return instance


def weather_week():
    return [
        {
            'temperature': value, 'temperature_min': value - 4, 'humidity': 80,
            'model_names': ['member'], 'data_source': ['B', 'A'][index % 2],
            'predictability_score': [49.9, 50, 75, 70, 80, 42, 90][index],
        }
        for index, value in enumerate([22, 35, 28, 10, 39, 30, 27])
    ]


def test_week_preserves_probability_thresholds_and_point_estimates(service, monkeypatch):
    # 相邻概率可能显示成同一百分比；日 P50 也可与点预测不同。
    probabilities = [.15, .1501, .3, .3001, .4998, .5, .5001]
    p75_values = [None, .4999, .5, .5001, 0, 1, 0]
    points = [12, 14, 19, 6, 30, 0, 10]
    predictions = [
        {
            'point_estimate': point, 'p50': 40 + i, 'p10': None if i == 0 else 2,
            'p90': 20, 'probability_exceed_p90': probabilities[i],
            'probability_exceed_p75': p75_values[i],
            'baseline': None if i == 1 else 12,
        }
        for i, point in enumerate(points)
    ]
    monkeypatch.setattr(service, 'predict_daily_visits', lambda temp, lags, month, dow: predictions[dow])
    rows, week = service.generate_7day_forecast(weather_week(), context={'pm25': 125})

    assert week['forecast_period'] == {'start': '2026-07-06', 'end': '2026-07-12'}
    assert week['generated_at'] == '2026-07-05 23:59:58'
    assert week['model_sources'] == ['A', 'B']
    assert [row['risk_level'] for row in rows] == [
        '正常', '黄色提醒', '黄色提醒', '橙色预警', '橙色预警', '橙色预警', '红色预警',
    ]
    assert rows[3]['probability_high_visits'] == 30.0
    assert rows[4]['probability_high_visits'] == 50.0
    assert [row['scenarios']['baseline'] for row in rows] == list(range(40, 47))
    assert week['scenario_totals'] == {
        'optimistic_total': 12.0, 'baseline_total': 91.0,
        'worst_case_total': 140.0, 'worst_case_extra': 49.0,
    }
    assert (week['total_expected_visits'], week['average_daily_visits']) == (91.0, 13.0)
    assert (week['high_risk_days'], week['overall_risk']) == (4, 'high')
    assert week['probability_products'] == {
        'days_prob_exceed_p90_ge50': 3, 'days_prob_exceed_p90_ge30': 5,
        'days_prob_exceed_p75_ge50': 3,
    }
    assert week['predictability'] == {'average_score': 65.3, 'low_predictability_days': 2}
    assert week['impact_likelihood_matrix']['cells'] == {
        'high': {'high': 1, 'medium': 1, 'low': 0},
        'medium': {'high': 0, 'medium': 0, 'low': 1},
        'low': {'high': 2, 'medium': 1, 'low': 1},
    }
    assert [rec['category'] for rec in week['recommendations']] == [
        '资源调配', '极端天气', '极端天气', '极端天气', '温差预警', '周末安排',
    ]
    assert [item['title'] for item in week['role_action_cards']['resident']] == ['居民日常行动', '复合暴露防护']
    assert '49.0 人次' in week['role_action_cards']['doctor'][0]['action']
    assert week['role_action_cards']['community'][0]['priority'] == 'high'


def test_sparse_dates_only_count_sources_from_selected_entries(service):
    end = START + timedelta(days=6)
    data = {
        (end + timedelta(days=3)).isoformat(): {'temperature': 19, 'data_source': 'unused'},
        **{(START + timedelta(days=i)).isoformat(): {'temperature': 22, 'data_source': 'used'}
           for i in range(1, 7)},
    }
    rows, summary = service.generate_7day_forecast(data, start_date=START)
    assert len(rows) == 7 and rows[0]['temperature']['forecast'] == 19.0
    assert summary['model_sources'] == ['used']
    assert summary['forecast_period']['end'] == end.isoformat()
    with pytest.raises(ValueError, match='insufficient forecast data for day 3'):
        service.generate_7day_forecast([21, 22], start_date=START)


@pytest.mark.parametrize(('threshold', 'overall'), [(0, 'low'), (17.5, 'medium'), (1, 'high')])
def test_week_keeps_overall_risk_labels(service, threshold, overall):
    service.visit_threshold_p90 = threshold
    _, summary = service.generate_7day_forecast([22] * 7)
    assert summary['overall_risk'] == overall


def test_rebuild_week_from_published_daily_rows(service):
    from services.forecast_summary import build_forecast_summary

    rows, summary = service.generate_7day_forecast(weather_week(), context={'aqi': 80})
    encoded = json.dumps(rows)
    published = json.loads(encoded)
    options = {'model_sources': {'B', 'A'}, 'generated_at': GENERATED, 'visit_mean': service.visit_mean}
    assert build_forecast_summary(published, **options) == summary
    assert json.dumps(published) == encoded

    # 逐日累加后才按原口径取整：这组一位小数可区分补偿求和与逐项相加。
    for row, point in zip(published, [8.3, 22.4, 6.1, 8.8, 5.8, 14.6, 11.5]):
        row['visits']['point_estimate'] = point
    rounded = build_forecast_summary(published, **options)
    assert rounded['scenario_totals']['baseline_total'] == 77.5
    assert rounded['total_expected_visits'] == 77.0


def test_forecast_api_returns_complete_daily_rows_and_week(authenticated_client, monkeypatch, service):
    monkeypatch.setattr(forecast_service, 'get_forecast_service', lambda: service)
    temps = [18, 22, 35, 21, 10, 30, 40]
    rows, summary = service.generate_7day_forecast(temps)
    with authenticated_client.session_transaction() as session:
        session['_csrf_token'] = 'forecast-csrf'
    for route in ('/api/v1/forecast/7day', '/api/forecast/7day'):
        response = authenticated_client.post(
            route, json={'forecast_temps': temps}, headers={'X-CSRF-Token': 'forecast-csrf'},
        )
        assert response.status_code == 200
        assert response.get_json() == {
            'success': True, 'data_source': 'provided_forecast_temps', 'forecasts': rows, 'summary': summary,
        }

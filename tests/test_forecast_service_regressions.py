# -*- coding: utf-8 -*-
"""Forecast service regression tests."""

import json
from datetime import date

import pytest

from core.time_utils import today_local, utcnow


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


def test_composite_exposure_uses_layer1_and_strips_future_aqi():
    from services.forecast_service import ForecastService

    service = ForecastService.__new__(ForecastService)

    # 7 日预报模式下即使传入 AQI，也必须剔除并明确标记 unavailable_forecast（绝不填 50 或 0.65 代理）
    forecast_res = service._composite_exposure_risk(
        temperature=36,
        temp_min=26,
        humidity=75,
        pm25=42,
        aqi=100,
        temp_max=39,
        wind_speed=2.0,
        is_forecast=True,
        air_quality_available=True,
    )
    assert forecast_res['status'] == 'ok'
    assert forecast_res['air_quality_mode'] == 'unavailable_forecast'
    assert forecast_res['pm25_source'] == 'unavailable_forecast'
    assert forecast_res['pm25_proxy'] is None
    assert forecast_res['inputs']['pm25']['used_value'] is None
    assert forecast_res['inputs']['pm25']['aqi_used'] is None
    assert 'air' not in forecast_res['normalized_components']
    assert forecast_res['score'] == forecast_res['final_score']

    # 非预报实况模式下启用已核实空气质量才进入 Layer 1 联合核计算
    obs_res = service._composite_exposure_risk(
        temperature=36,
        temp_min=26,
        humidity=75,
        pm25=42,
        aqi=120,
        temp_max=39,
        wind_speed=2.0,
        is_forecast=False,
        air_quality_available=True,
    )
    assert obs_res['status'] == 'ok'
    assert obs_res['air_quality_mode'] == 'observed'
    assert obs_res['pm25_proxy'] == 42.0
    assert 'air' in obs_res['normalized_components']

    # 缺失核心气温或模拟气象 fail-closed
    missing_temp = service._composite_exposure_risk(temperature=None, temp_min=None, humidity=None)
    assert missing_temp['status'] == 'unavailable'
    assert missing_temp['score'] is None
    assert missing_temp['H_t'] is None

    mock_res = service._composite_exposure_risk(
        temperature=34, temp_min=25, humidity=70, is_forecast=True, is_mock=True
    )
    assert mock_res['status'] == 'unavailable'
    assert mock_res['score'] is None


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
        'data_source': 'QWeather', 'wind_speed': 2, 'wind_speed_unit': 'm/s', 'condition': '晴',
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


def test_temperature_scenario_exposes_signals_without_fabricating_probabilities():
    from services.forecast_service import ForecastService

    service = ForecastService()
    dates = [0, 35, 34.99, 25, 23, 5, 3]
    days, summary = service.generate_7day_forecast(dates, start_date=date(2026, 7, 1))
    assert [day['horizon_day'] for day in days] == [f'H{i}' for i in range(7)]
    assert [day['lead_day'] for day in days] == list(range(7))
    assert [day['temperature']['corrected'] for day in days] == dates
    for item in days:
        assert item['scenario'] and item['risk_score'] is None
        assert item['visits']['point_estimate'] is None and item['probability_high_visits'] is None
        assert item['visits']['p10'] is item['visits']['p90'] is None
    assert [d['signals'][0]['code'] if d['signals'] else None for d in days] == [
        'cold', 'heat', None, None, None, 'cold', 'cold',
    ]
    assert not summary['weather_available'] and not summary['clinical_available']
    assert service.predict_daily_visits(0)['temperature'] == 0
    assert service.predict_daily_visits(36)['signals'][0]['code'] == 'heat'


@pytest.mark.parametrize('change', [
    {'temperature_mean': float('nan')}, {'temperature_min': True}, {'temperature_max': 130},
    {'temperature_ensemble_p50': 1}, {'temperature_ensemble_p90': 6}, {'temperature_ensemble_mean': 11},
    {'temperature_max': -0.001}, {'temperature_mean': 10}, {'temperature_mean_kind': 'daily_average'},
    {'forecast_point_hash': 'a' * 64}, {'location_code': 'other'}, {'date': '2026-02-30'},
    {'temperature_unit': '°F'}, {'source': 'other'}, {'is_mock': True}, {'is_demo': True},
    {'is_stale': True}, {'data_tier': 'unavailable'}, {'update_time_kind': 'retrieved'},
    {'update_time': '2018-01-01T00:00:00+08:00'},
])
def test_one_malformed_day_blocks_the_batch(app, change):
    from services.forecast_service import ForecastService
    from week_inputs import week

    rows, meta = week()
    rows[0].update(change)
    with app.app_context(), pytest.raises(ValueError):
        ForecastService().generate_7day_forecast(rows, context={'forecast_meta': meta})


def test_missing_clock_or_one_day_omitted_cannot_be_treated_as_a_week(app):
    from services.forecast_service import ForecastService
    from week_inputs import week

    rows, meta = week()
    with app.app_context():
        for data, info in ((rows, {}), (rows[:6], meta), (rows[1:] + rows[:1], meta),
                           (rows, dict(meta, is_demo=True)), (rows, dict(meta, negative_cache=True))):
            with pytest.raises(ValueError):
                ForecastService().generate_7day_forecast(data, context={'forecast_meta': info})


def test_legacy_calibration_and_self_signed_changes_do_not_certify_predictions(tmp_path):
    from services.clinic_protocol import protocol, fingerprint
    from services.forecast_service import ForecastService

    service = ForecastService()
    assert service.protocol_matches and service.calibration_status == 'development'
    path = tmp_path / 'protocol.json'
    sealed = protocol()
    path.write_text(json.dumps(sealed))
    service = ForecastService(calibration_path=path)
    assert service.protocol_matches
    # 运行过程中替换文件也应失效，自报摘要不能修改已锁定的计算约定。
    body = json.dumps(sealed)
    path.write_text('{"status":"changed",' + body[1:])
    assert not ForecastService(calibration_path=path).protocol_matches
    payload = dict(sealed)
    payload.pop('integrity')
    payload['frozen_parameters']['review_line'] = 0.01
    payload['frozen_parameters_sha256'] = fingerprint(payload['frozen_parameters'])
    path.write_text(json.dumps(dict(payload, integrity={'payload_sha256': fingerprint(payload)})))
    assert service.forecast_clinic_day(today_local(), 0)['reason'] == 'protocol_mismatch'
    path.write_text('{"calibration_status":"verified"}')
    assert ForecastService(calibration_path=path).calibration_status == 'unavailable'


def test_display_and_scenario_requests_never_write_archive(app, db_session, authenticated_client, monkeypatch):
    from core.db_models import ForecastVintage
    from services.forecast_batches import persist_forecast_vintages
    from services.forecast_service import ForecastService
    from core.heat_inputs import LOCAL
    from week_inputs import week, use_week

    rows, meta = week(at=utcnow())
    # 未知附注不能进入归档，显示请求不能触发归档。
    rows[0]['note'] = '不可归档的附加字段'
    use_week(monkeypatch, rows, meta)
    assert authenticated_client.get('/forecast-7day').status_code == 200
    with app.app_context():
        ForecastService().generate_7day_forecast([12] * 7)
        assert ForecastVintage.query.count() == 0
        assert persist_forecast_vintages(rows) == 0
        assert persist_forecast_vintages(rows, meta=meta) == 0
        rows[0].pop('note')
        assert persist_forecast_vintages(rows, meta=meta) == 7
        assert persist_forecast_vintages(rows, meta=meta) == 0
        values = ForecastVintage.query.order_by(ForecastVintage.target_date).all()
        assert len(values) == 7 and [v.lead_day for v in values] == list(range(7))
        assert all('不可归档' not in v.payload_json and 'visits' not in v.payload_json for v in values)
        assert all(v.issue_date == utcnow().astimezone(LOCAL).date() for v in values)
        rows[1].update(temperature_max=36, temperature_mean=30.5)
        assert persist_forecast_vintages(rows, meta=meta) == 1
        assert ForecastVintage.query.count() == 8
        om, info = week('Open-Meteo')
        assert persist_forecast_vintages(om, meta=info) == 0


def test_forecast_cards_ignore_unsupported_proxy_scores_and_unverified_clinic_results():
    from services.forecast_cards import build_forecast_cards
    from week_inputs import week

    rows, _ = week()
    arbitrary = [{'date': d['date'], 'probability_high_visits': 82.0,
                  'visits': {'probability_method': 'normal_approximation', 'point_estimate': 100},
                  'composite_exposure': {'score': 72, 'pm25_source': 'aqi_proxy'}} for d in rows]
    for day in build_forecast_cards(rows, arbitrary, today_local(), {'clinical_available': True}):
        assert day['probability_high_visits'] is None and day['visits'] is None
        assert not day['risk_available'] and day['risk_score'] is None and day['risk_level'] == 'unknown'
    for day in build_forecast_cards(rows, list(reversed(arbitrary)), today_local()):
        assert day['risk_score'] is None


def test_forecast_cards_astro_uv_roles_and_weather_are_independent(app):
    from services.forecast_cards import build_forecast_cards, build_weather_only_forecast_cards
    from services.forecast_service import ForecastService
    from week_inputs import week

    rows, meta = week()
    with app.app_context():
        data, summary = ForecastService().generate_7day_forecast(rows, context={'forecast_meta': meta})
    cards = build_forecast_cards(rows, data, today_local(), summary)
    assert len(cards) == 7
    assert cards[0]['sunrise'] == '05:28' and cards[0]['sunset'] == '19:10' and cards[0]['uv_index'] == 6
    assert not cards[0]['risk_components']['variability']
    assert cards[1]['risk_components']['variability'] is not None
    assert cards[1]['composite_final_score'] == cards[1]['risk_score'] == data[1]['risk_score']
    assert cards[1]['lag_source'] == 'previous_forecast_day'
    assert cards[2]['temp_high'] == 34.99 and cards[2]['precipitation_mm'] == 0.5
    assert all(c['air_quality_mode'] == 'unavailable_forecast' for c in cards)
    assert all(c['probability_high_visits'] is None for c in cards)
    assert set(summary['role_action_cards']) == {'caregiver', 'doctor', 'resident', 'community'}
    assert all(a['action'] for role in summary['role_action_cards'].values() for a in role)
    assert all(not d['risk_available'] for d in build_weather_only_forecast_cards(week('Open-Meteo')[0], today_local()))


def test_forecast_page_embeds_only_actual_recalculation_inputs(authenticated_client, monkeypatch):
    from html.parser import HTMLParser
    from week_inputs import week, use_week

    rows, meta = week()
    use_week(monkeypatch, rows, meta)
    body = authenticated_client.get('/forecast-7day').get_data(as_text=True)
    contexts = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            fields = dict(attrs)
            if 'data-metric-info' not in fields or 'data-metric-context' not in fields:
                return
            if fields['data-metric-info'] == 'forecast_exposure_score':
                contexts.append(json.loads(fields['data-metric-context']))

    Parser().feed(body)
    assert len(contexts) == 7
    assert contexts[0]['最低温'] == 0 and contexts[2]['最高温'] == 34.99
    assert contexts[0]['温度波动分项'] is None and contexts[1]['温度波动分项'] is not None
    assert all(c['最终评分'] is not None and 'PM2.5来源' not in c for c in contexts)
    assert '默认AQI' not in body and '天气暴露分' in body

# -*- coding: utf-8 -*-
"""P0 气象预警、热指数、预报校准、缓存连续热日与紧急分流精准回归测试。"""
import json
from datetime import date, timedelta

import pandas as pd
import pytest


# -------------------- HeatActionService --------------------


def test_heat_index_nws_domain_and_zero_score_attribution():
    from services.heat_action_service import HeatActionService

    svc = HeatActionService()

    # 冬季低温高湿不得再触发 Rothfusz 伪热风险。
    winter = svc.calculate_heat_risk({'temperature': 0.0, 'temperature_min': -2.0, 'humidity': 90.0})
    assert winter['heat_index'] == 0.0
    assert winter['risk_score'] == 0.0
    assert winter['risk_level'] == 'low'
    reasons = svc.build_risk_reasons(winter)
    assert [item['weight'] for item in reasons] == [0, 0, 0]

    cool = svc.calculate_heat_risk({'temperature': 5.0, 'temperature_min': 2.0, 'humidity': 85.0})
    assert cool['heat_index'] == 5.0
    assert cool['risk_score'] == 0.0

    # 夏季典型高温高湿保持原有极端评估。
    summer = svc.calculate_heat_risk({'temperature': 37.0, 'temperature_min': 29.0, 'humidity': 70.0})
    assert summer['heat_index'] == 58.2
    assert summer['risk_level'] == 'extreme'

    # 低湿高温（RH < 13%）应用 NWS 干燥修正。
    dry_heat = svc._heat_index_c(35.0, 10.0)
    assert dry_heat == pytest.approx(31.9, abs=0.1)

    # NaN 输入按缺失安全处理，不触发异常或虚假高分。
    nan_res = svc.calculate_heat_risk({'temperature': float('nan'), 'humidity': float('inf')})
    assert nan_res['heat_index'] is None
    assert nan_res['risk_score'] == 0.0


# -------------------- weather_alerts --------------------


def test_weather_alerts_parsing_units_cold_threshold_and_cma_grading():
    from services.weather_alerts import (
        generate_weather_alert,
        identify_extreme_weather,
        parse_weather_number,
    )

    assert parse_weather_number(True) is None
    assert parse_weather_number(False) is None
    assert parse_weather_number(float('nan')) is None
    assert parse_weather_number(float('inf')) is None
    assert parse_weather_number('36.5') == 36.5

    # 缺失字段不按 0°C/0% 填充误触发。
    assert identify_extreme_weather({}) == {'is_extreme': False, 'conditions': []}

    # QWeather km/h 风速换算为 m/s：12 km/h = 3.3 m/s 不报强风；45 km/h = 12.5 m/s 报强风。
    mild_wind = identify_extreme_weather({'data_source': 'QWeather', 'wind_speed': 12.0})
    assert not any(c['type'] == '强风' for c in mild_wind['conditions'])
    strong_wind = identify_extreme_weather({'data_source': 'QWeather', 'wind_speed': 45.0})
    assert any(c['type'] == '强风' for c in strong_wind['conditions'])

    # 估算占位 AQI 不触发空气污染预警。
    est_aqi = identify_extreme_weather({'aqi': 250, 'aqi_estimated': True})
    assert not est_aqi['is_extreme']

    # 单灾种 CMA 阈值分级：41°C -> 红色预警，38°C -> 橙色预警。
    assert generate_weather_alert('都昌', {'temperature': 41.0})['alert_level'] == '红色预警'
    assert generate_weather_alert('都昌', {'temperature': 38.0})['alert_level'] == '橙色预警'

    # 3 个中度风险复合升级为橙色而非红色预警。
    three_medium = generate_weather_alert(
        '都昌',
        {'temperature': 25.0, 'humidity': 90.0, 'wind_speed': 12.0, 'aqi': 160},
    )
    assert three_medium['alert_level'] == '橙色预警'

    # 都昌亚热带冰点阈值：< 0°C 触发低温。
    freeze = identify_extreme_weather({'temperature': -2.0})
    assert any(c['type'] == '低温' and c['severity'] == '中' for c in freeze['conditions'])


# -------------------- ForecastService --------------------


def test_forecast_quantile_mapping_unbiased_and_lag_uses_corrected_temps(monkeypatch):
    from services.forecast_service import ForecastService

    svc = ForecastService.__new__(ForecastService)
    dates = pd.date_range('2025-07-01', periods=10, freq='D')
    svc.weather_history = pd.DataFrame({'date': dates, 'tmean': [28.0, 29.0, 30.0, 31.0, 32.0, 33.0, 34.0, 33.0, 31.0, 29.0]})
    svc.qm_params = {}
    svc._calculate_qm_params()
    assert svc.qm_params['monthly_means'][7] == pytest.approx(31.0)
    svc.visit_threshold_p90 = 20.0
    svc.visit_mean = 10.0
    svc.max_observed_daily_visits = 30

    # 第 7 天 37.0°C 不再被人为扣除 3.0°C。
    corrected, meta = svc.quantile_mapping(37.0, lead_day=7, model_spread=1.0)
    assert corrected == 37.0
    assert meta['bias_correction'] == 0.0

    # 验证 generate_7day_forecast 将当日及前日校正温传入 lag0..lagN。
    seen_lags = []

    class FakeDLNM:
        seasonal_baseline = {}

        def calculate_rr(self, temperature, lag_temps=None):
            seen_lags.append((temperature, list(lag_temps or [])))
            return 1.2, {}

        def identify_extreme_weather_events(self, _temp):
            return []

    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: FakeDLNM())
    start = date(2026, 7, 10)
    temps = [35.0, 36.0, 37.0, 38.0, 37.0, 36.0, 35.0]
    svc.generate_7day_forecast(temps, start_date=start)
    assert len(seen_lags) == 7
    assert seen_lags[0][1][0] == 35.0
    assert seen_lags[1][1][0] == 36.0 and seen_lags[1][1][1] == 35.0


# -------------------- core.weather --------------------


def test_consecutive_hot_days_resolves_county_and_guards_nan(app, db_session):
    from core.db_models import WeatherData
    from core.weather import get_consecutive_hot_days

    app.config['DEMO_MODE'] = False
    target = date(2026, 7, 20)
    for delta in (1, 2, 3):
        db_session.add(WeatherData(
            location='都昌县',
            date=target - timedelta(days=delta),
            temperature=33.0,
            temperature_max=37.0,
            temperature_min=26.0,
        ))
    db_session.commit()

    # 村庄名称自动解析回县级观测序列（前 3 天 + 今日 = 4 天）。
    assert get_consecutive_hot_days('牛家垄周村', target_date=target, today_max=38.0) == 4
    # NaN 当日最高温必须返回 0，不能因 NaN < 35 为 False 被误计为高温日。
    assert get_consecutive_hot_days('牛家垄周村', target_date=target, today_max=float('nan')) == 0


def test_weather_cache_preserves_real_row_on_fetcher_failure(app, db_session):
    from core.db_models import WeatherCache
    from core.time_utils import utcnow
    from core.weather import get_weather_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    app.extensions['redis_client'] = None
    real_payload = {
        'temperature': 33.0,
        'temperature_max': 36.0,
        'temperature_min': 25.0,
        'humidity': 65.0,
        'data_source': 'QWeather',
        'is_mock': False,
    }
    stale_row = WeatherCache(
        location='都昌县',
        fetched_at=utcnow() - timedelta(hours=2),
        payload=json.dumps(real_payload, ensure_ascii=False),
        is_mock=False,
    )
    db_session.add(stale_row)
    db_session.commit()

    class FailingFetcher:
        def get_current_weather(self, _location):
            raise RuntimeError('upstream timeout')

    register_weather_fetcher(FailingFetcher())
    returned, from_cache = get_weather_with_cache('都昌县')
    assert from_cache is False
    assert returned['is_mock'] is True

    db_session.expire_all()
    row = WeatherCache.query.filter_by(location='都昌县').one()
    assert row.is_mock is False
    assert json.loads(row.payload)['data_source'] == 'QWeather'


# -------------------- emergency_triage --------------------


def test_emergency_triage_negation_keywords_and_env_split(monkeypatch):
    from services.emergency_triage import triage_symptoms

    negated = triage_symptoms('老人没有胸痛，也无呼吸困难，只是有点累')
    assert negated['is_emergency'] is False
    assert negated['matched_keywords'] == []

    pivoted = triage_symptoms('虽然没有胸痛，但突然呼吸困难')
    assert pivoted['is_emergency'] is True
    assert pivoted['matched_keywords'] == ['呼吸困难']

    heatstroke = triage_symptoms('老人疑似热射病，高热无汗、叫不醒')
    assert heatstroke['is_emergency'] is True
    assert '热射病' in heatstroke['matched_keywords']

    monkeypatch.setenv('EMERGENCY_TRIAGE_KEYWORDS', '胸痛 气促')
    env_hit = triage_symptoms('突然气促')
    assert env_hit['is_emergency'] is True
    assert env_hit['matched_keywords'] == ['气促']


# -------------------- alert_evaluation --------------------


def test_alert_cap_semantics_level_precedence_and_unlikely():
    from services.alert_evaluation import alert_cap_semantics

    sev, cert, urg = alert_cap_semantics('黄色预警', '空气污染', 'AQI达180，严重影响呼吸系统')
    assert sev == 'Moderate'
    assert cert in {'Possible', 'Likely', 'Observed', 'Unlikely'}

    sev_u, cert_u, urg_u = alert_cap_semantics('橙色预警', '高温', '受冷空气影响不太可能出现极端高温')
    assert sev_u == 'Severe'
    assert cert_u == 'Unlikely'
    assert urg_u == 'Future'

    _, cert_en, urg_en = alert_cap_semantics('Severe', 'heat', 'unlikely to intensify')
    assert cert_en == 'Unlikely'
    assert urg_en == 'Future'

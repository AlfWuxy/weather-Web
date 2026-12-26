"""离线供应商响应通过实际天气服务解析，核对可选观测与历史回退。"""
from unittest.mock import Mock

import pytest


@pytest.fixture
def provider(monkeypatch):
    from services import weather_service

    service = weather_service.WeatherService()
    service.api_base_url = 'https://weather.invalid/v7'
    service.canonical_location = '116.2,29.27'
    service.qweather_key = 'synthetic'
    response = Mock(status_code=200)
    monkeypatch.setattr(weather_service.requests, 'get', Mock(return_value=response))
    monkeypatch.setattr(weather_service, 'reserve_qweather_request', lambda _endpoint: True)
    monkeypatch.setattr(weather_service, '_record_external_api_timing', lambda *_args: None)
    return service, response


@pytest.mark.parametrize('pressure,wind,feels_like,aqi,pm25,expected', [
    ('NaN', False, 'inf', True, False, (None, None, 18.5, None, None)),
    ('0', 0, '0', '0', 0, (0.0, 0.0, 0.0, 0, 0.0)),
    (10**450, '-inf', True, 501, '-0.5', (None, None, 18.5, None, None)),
], ids=['invalid-optional', 'zero', 'range-and-overflow'])
def test_qweather_current_and_air_keep_valid_fields(
        provider, monkeypatch, pressure, wind, feels_like, aqi, pm25, expected):
    service, response = provider
    monkeypatch.setattr(service, '_resolve_qweather_current_temperature_range',
                        lambda _location: (22, 15, 'daily', 'high'))
    response.json.side_effect = [
        {'code': '200', 'now': {'temp': '18.5', 'humidity': '0', 'pressure': pressure,
                                 'windSpeed': wind, 'feelsLike': feels_like}},
        {'indexes': [{'code': 'cn-mee', 'aqi': aqi}],
         'pollutants': [{'code': 'pm2p5', 'concentration': {'value': pm25}}]},
    ]
    result = service.get_current_weather('合成地点')
    assert result['data_source'] == 'QWeather' and result['temperature'] == 18.5
    assert result['weather_condition'] == '未知'
    assert tuple(result[key] for key in ('pressure', 'wind_speed', 'feels_like', 'aqi', 'pm25')) == expected


def test_qweather_missing_wind_and_description_are_unknown_but_zero_is_real(provider):
    service, response = provider
    daily = [{'fxDate': '2026-07-10', 'tempMax': '8', 'tempMin': '0', 'humidity': '60',
              'windSpeedDay': 'inf', 'pop': True},
             {'fxDate': '2026-07-11', 'tempMax': '8', 'tempMin': '0', 'humidity': '60',
              'windSpeedDay': '0', 'pop': '0'}]
    response.json.return_value = {'code': '200', 'daily': daily}
    result = service.get_qweather_daily_forecast('合成地点', days=2)
    assert result['success'] is True
    assert [(row['wind_speed'], row['precip_probability']) for row in result['daily']] == [(None, None), (0, 0)]
    for row in result['daily']:
        assert row['condition'] == row['condition_night'] == '未知'


def test_openmeteo_daily_preserves_slots_without_filling_missing_temperatures(provider):
    service, response = provider
    response.json.return_value = {'daily': {
        'time': ['2026-07-10', '2026-07-11', '2026-07-12', '2026-07-13'],
        'temperature_2m_max': ['inf', '0', 25, 25], 'temperature_2m_min': [15, '-1.4', False, 15],
        'precipitation_probability_max': [80, '0', True], 'weather_code': [95, 0],
    }}
    rows = service._get_openmeteo_forecast('合成地点', days=4)
    assert [(r['date'], r['temperature_max'], r['temperature_min'], r['temperature_mean'],
             r['precip_probability'], r['condition']) for r in rows] == [
        ('2026-07-10', None, 15, None, 80, '雷阵雨'),
        ('2026-07-11', 0, -1.4, -0.7, 0, '晴'),
        ('2026-07-12', 25, None, None, None, '未知'),
        ('2026-07-13', 25, 15, 20, None, '未知'),
    ]


def test_openmeteo_current_uses_hourly_when_daily_extremes_are_invalid(provider, monkeypatch):
    service, response = provider
    response.json.return_value = {'current': {'temperature_2m': 0},
                                  'daily': {'temperature_2m_max': ['NaN'], 'temperature_2m_min': [False]}}
    hourly = Mock(return_value=(4, -2, 'medium'))
    monkeypatch.setattr(service, '_get_openmeteo_hourly_extremes', hourly)
    result = service._get_openmeteo_weather('合成地点')
    hourly.assert_called_once_with(116.2, 29.27)
    assert (result['temperature_max'], result['temperature_min'], result['temperature_range_source']) == (4, -2, 'hourly')


def test_openmeteo_nowcast_handles_missing_values_and_uses_rounded_rain_window(provider):
    service, response = provider
    response.json.return_value = {'hourly': {
        'time': ['08:00', '09:00'], 'precipitation_probability': [True, '39.96'],
        'precipitation': ['NaN', '0'], 'temperature_2m': ['inf', '-2.55'],
    }}
    result = service.get_short_term_nowcast(hours=2)
    assert [(r['precipitation_probability'], r['precipitation_mm'], r['temperature'], r['risk_level'])
            for r in result['timeline']] == [(None, None, None, None), (40, 0, -2.5, '低')]
    assert result['rain_windows'] == [{'start_time': '09:00', 'end_time': '09:00', 'max_probability': 40}]


def test_multimodel_mean_ignores_invalid_samples_but_keeps_zero(provider):
    service, _ = provider
    qweather = [{'date': '2026-07-10', 'temperature_mean': '0', 'temperature_max': 6, 'temperature_min': -2},
                {'date': '2026-07-11', 'temperature_mean': True}]
    openmeteo = [{'date': '2026-07-10', 'temperature_mean': 'inf', 'temperature_max': 'inf', 'temperature_min': 0},
                 {'date': '2026-07-11', 'temperature_mean': 10**450}]
    rows = service._merge_multimodel_forecast(qweather, openmeteo)
    assert rows[0]['model_names'] == ['QWeather']
    assert rows[0]['data_source'] == 'QWeather'
    assert [(r['date'], r['model_count'], r['temperature_ensemble_mean'],
             r['temperature_max'], r['temperature_min']) for r in rows] == [('2026-07-10', 1, 0, 4, -4)]


def test_respiratory_risk_excludes_invalid_aqi(provider):
    service, _ = provider
    profile = {'chronic_diseases': ['呼吸系统疾病']}
    assert service.calculate_risk_index({'aqi': 'inf'}, profile)['risk_score'] == 0
    assert service.calculate_risk_index({'aqi': '101'}, profile)['risk_score'] == 40


def test_excluded_member_does_not_supply_weather_or_widen_the_range(provider):
    service, _ = provider
    qweather = [{'date': '2026-07-10', 'temperature_mean': False, 'temperature_max': 35,
                 'temperature_min': 0, 'condition': '晴'}]
    openmeteo = [{'date': '2026-07-10', 'temperature_mean': 10, 'temperature_max': 12,
                  'temperature_min': 8, 'condition': '雨'}]
    day, = service._merge_multimodel_forecast(qweather, openmeteo)
    assert day['model_count'] == 1
    assert day['model_names'] == ['Open-Meteo']
    assert day['data_source'] == 'Open-Meteo'
    assert (day['temperature_max'], day['temperature_min'], day['condition']) == (12, 8, '雨')


@pytest.mark.parametrize('current', [{}, {'temperature_2m': False}, {'temperature_2m': 'Inf'},
                                     {'temperature_2m': 10**450}])
def test_openmeteo_does_not_manufacture_missing_current_temperature(provider, current):
    service, response = provider
    response.json.return_value = {'current': current,
                                  'daily': {'temperature_2m_max': [4], 'temperature_2m_min': [-2]}}
    assert service._get_openmeteo_weather('都昌') is None


@pytest.mark.parametrize('weather_code', [None, 777, True, 1.5])
def test_openmeteo_reports_missing_optional_measurements_separately(provider, weather_code):
    service, response = provider
    response.json.return_value = {'current': {'temperature_2m': 0, 'wind_speed_10m': False, 'weather_code': weather_code},
                                  'daily': {'temperature_2m_max': [4], 'temperature_2m_min': [-2]}}
    observation = service._get_openmeteo_weather('都昌')
    assert observation['temperature'] == 0
    for key in ('humidity', 'wind_speed', 'pressure'):
        assert observation[key] is None
    assert observation['weather_condition'] == '未知'


@pytest.mark.parametrize('description,expected', [
    (True, '未知'), (['晴'], '未知'), ('   ', '未知'), ('小雨', '小雨'),
])
def test_qweather_and_historical_cache_require_text_description(provider, monkeypatch, description, expected):
    from core.weather_values import current_observation

    service, response = provider
    monkeypatch.setattr(service, '_resolve_qweather_current_temperature_range',
                        lambda _location: (22, 15, 'daily', 'high'))
    monkeypatch.setattr(service, '_get_qweather_air_quality', lambda *args, **kwargs: {})
    response.json.return_value = {'code': '200', 'now': {'temp': '18', 'humidity': 50, 'text': description}}
    observation = service.get_current_weather('合成地点')
    assert observation['data_source'] == 'QWeather'
    assert observation['weather_condition'] == expected
    cache = {**observation, 'weather_condition': description}
    assert current_observation(cache)['weather_condition'] == expected
    assert cache['weather_condition'] == description


def test_service_exposes_original_daily_entry_points_without_parallel_implementations():
    from services.daily_weather_forecast import merge_daily_forecasts, normalize_qweather_day
    from services.weather_service import WeatherService

    assert WeatherService._normalize_qweather_daily_entry is normalize_qweather_day
    assert WeatherService._merge_multimodel_forecast is merge_daily_forecasts


@pytest.mark.parametrize("field", ["tempMax", "tempMin", "humidity"])
def test_qweather_request_and_cache_reject_the_same_incomplete_day(provider, monkeypatch, field):
    from core.weather import _valid_qweather_only_forecast
    from services.daily_weather_forecast import normalize_qweather_day

    service, _ = provider
    good = {"fxDate": "2026-07-10", "tempMax": "0", "tempMin": "-1", "humidity": "0"}
    bad = {**good, "fxDate": "2026-07-11", field: "nan"}
    days = [good, bad]
    monkeypatch.setattr(service, "_request_qweather_daily", lambda *_args: ({"daily": days}, None))
    assert service.get_qweather_daily_forecast(days=1)["success"]
    assert not service.get_qweather_daily_forecast(days=2)["success"]
    normalized = [normalize_qweather_day(day) for day in days]
    assert _valid_qweather_only_forecast(normalized, days=1)
    assert not _valid_qweather_only_forecast(normalized, days=2)


def test_ensemble_uses_last_day_per_provider_and_first_valid_source_for_description():
    from services.daily_weather_forecast import merge_daily_forecasts

    first, second, third = "2026-07-10", "2026-07-11", "2026-07-12"
    qweather = [
        {"date": third, "temperature_mean": 10},
        {"date": first, "temperature_mean": 12, "condition": "晴"},
        {"forecast_date": first, "temperature_mean": 0, "condition": "小雨"},
    ]
    other = [
        {"date": second, "temperature_mean": 2, "condition": "阴"},
        {"date": first, "temperature_mean": 4, "condition": "多云"},
    ]
    days = merge_daily_forecasts(qweather, other, days=2)
    assert [(d["date"], d["condition"], d["model_names"], d["temperature_ensemble_mean"]) for d in days] == [
        (first, "小雨", ["QWeather", "Open-Meteo"], 2),
        (second, "阴", ["Open-Meteo"], 2),
    ]


@pytest.mark.parametrize("path", ["/api/weather/nowcast", "/api/v1/weather/nowcast"])
def test_nowcast_never_bridges_unknown_hours_or_uses_unknown_values_as_peak(
    app, client, provider, monkeypatch, path
):
    service, response = provider
    monkeypatch.setitem(app.extensions, "weather_fetcher", service)
    times = [f"2026-07-10T{hour:02d}:00" for hour in (7, 8, 9, 11, 12, 13)]
    response.json.return_value = {"hourly": {
        "time": times, "precipitation_probability": [50, None, 80, "80", 42, 0],
        "precipitation": [1.2, -1, "nan", 0], "temperature_2m": [0, "inf", 15],
        "weather_code": [61, 777],
    }}
    result = client.get(path + "?hours=6")
    assert result.status_code == 200
    data = result.get_json()["data"]
    rows = data["timeline"]
    assert data["available"] and data["replay"] == {"frame_interval_minutes": 60, "total_frames": 6}
    assert [r["precipitation_probability"] for r in rows] == [50, None, 80, 80, 42, 0]
    assert [r["risk_level"] for r in rows] == ["中", None, "高", "高", "中", "低"]
    assert rows[0]["condition"] == "小雨" and rows[1]["condition"] == "未知"
    assert rows[0]["temperature"] == 0 and rows[1]["temperature"] is None
    assert rows[-1]["temperature"] is None
    assert [r["precipitation_mm"] for r in rows] == [1.2, None, None, 0, None, None]
    assert data["peak"] == rows[2]
    assert data["rain_window"] == data["rain_windows"][0]
    assert data["rain_windows"] == [
        {"start_time": times[i], "end_time": times[j], "max_probability": value}
        for i, j, value in [(0, 0, 50), (2, 2, 80), (3, 4, 80)]
    ]


@pytest.mark.parametrize("probabilities", [[], [None, True], ["-0.1", "101"], ["nan", "inf"], "60"])
def test_nowcast_without_one_measured_probability_is_unavailable(provider, probabilities):
    service, response = provider
    response.json.return_value = {"hourly": {
        "time": ["08:00", "09:00"], "precipitation_probability": probabilities,
        "temperature_2m": [18, 22], "precipitation": [0, 1],
    }}
    data = service.get_short_term_nowcast(hours=2)
    assert not data["available"] and data["timeline"] == []
    assert data["peak"] is None and data["rain_window"] is None and data["rain_windows"] == []
    assert data["replay"]["total_frames"] == 0


def test_nowcast_does_not_shift_measurements_across_invalid_times(provider):
    service, response = provider
    response.json.return_value = {"hourly": {
        "time": ["08:00", None, "无效", "11:00"], "precipitation_probability": [0, 90, 95, 50],
    }}
    data = service.get_short_term_nowcast(hours=4)
    assert [r["time"] for r in data["timeline"]] == ["08:00", "11:00"]
    assert data["peak"]["precipitation_probability"] == 50
    assert data["rain_windows"] == [{"start_time": "11:00", "end_time": "11:00", "max_probability": 50}]


@pytest.mark.parametrize('times,expected_windows', [
    (['23:00', '00:00', '01:00'], 1),
    (['23:00', '01:00', '02:00'], 2),
    (['2026-07-10T23:00', '2026-07-11T00:00', '2026-07-11T01:00'], 1),
    (['2026-07-10T23:00', '2026-07-12T00:00', '2026-07-12T01:00'], 2),
])
def test_rain_windows_require_consecutive_hours(times, expected_windows):
    from services.precipitation_nowcast import build_precipitation_nowcast

    hourly = {'time': times, 'precipitation_probability': [70, 80, 40]}
    data = build_precipitation_nowcast(hourly, 3)
    assert len(data['rain_windows']) == expected_windows
    assert data['rain_window'] == {
        'start_time': times[0],
        'end_time': times[-1] if expected_windows == 1 else times[0],
        'max_probability': 80 if expected_windows == 1 else 70,
    }


def test_mean_only_ensemble_keeps_statistics_without_inventing_extremes_or_weather():
    from services.daily_weather_forecast import merge_daily_forecasts

    day, = merge_daily_forecasts([{'date': '2026-07-10', 'temperature_mean': 0}], [])
    assert day['temperature_ensemble_mean'] == 0
    assert day['temperature_max'] is None and day['temperature_min'] is None
    assert day['condition'] == day['condition_night'] == '未知'


@pytest.mark.parametrize('description', [None, False, '   ', 42, ['晴']])
def test_daily_description_requires_weather_text(description):
    from services.daily_weather_forecast import normalize_qweather_day

    day = normalize_qweather_day({'textDay': description, 'textNight': ' 多云 ', 'windSpeedDay': '0'})
    assert day['condition'] == '未知'
    assert day['condition_night'] == '多云'
    assert day['wind_speed'] == 0


def test_missing_days_cannot_move_a_late_forecast_to_the_start_of_the_window():
    from services.daily_weather_forecast import merge_daily_forecasts, normalize_openmeteo_days

    dates = [f'2026-07-{day:02}' for day in range(1, 8)]
    days = normalize_openmeteo_days({
        'time': dates, 'temperature_2m_max': [None] * 6 + [25], 'temperature_2m_min': [None] * 6 + [15],
    }, 7)
    seventh, = merge_daily_forecasts([], days)
    assert seventh['date'] == dates[-1]
    assert seventh['predictability_score'] == 82
    assert merge_daily_forecasts([{'date': d} for d in dates], days) == [seventh]


@pytest.mark.parametrize('field', ['temperature_2m_max', 'temperature_2m_min', 'time'])
def test_openmeteo_column_cannot_be_a_string(field):
    from services.daily_weather_forecast import normalize_openmeteo_days

    columns = {'time': ['2026-07-10', '2026-07-11'], 'temperature_2m_max': [2, 5],
               'temperature_2m_min': [1, 5]}
    columns[field] = '25'
    assert normalize_openmeteo_days(columns, 2) == []


def test_generic_daily_forecast_rejects_invalid_extremes_and_failed_sources(provider, monkeypatch):
    service, _ = provider
    invalid = {'daily': [{'fxDate': '2026-07-01', 'tempMax': '15', 'tempMin': '25', 'humidity': '60'}]}
    monkeypatch.setattr(service, '_request_qweather_daily', lambda *_args: (invalid, None))
    service.use_openmeteo_fallback = False
    assert service.get_qweather_daily_forecast(days=1)['success'] is False
    assert service.get_weather_forecast(days=1) == []
    monkeypatch.setattr(service, '_request_qweather_daily', lambda *_args: (None, 'invalid_json'))
    assert service.get_weather_forecast(days=1) == []


def test_missing_first_date_cannot_extend_the_requested_window():
    from services.daily_weather_forecast import merge_daily_forecasts, normalize_openmeteo_days

    days = normalize_openmeteo_days({
        'time': ['2026-02-01', '2026-02-02'], 'temperature_2m_max': [None, 25], 'temperature_2m_min': [15, 15],
    }, 2)
    later = [{'date': '2026-02-03', 'temperature_mean': 0}]
    only, = merge_daily_forecasts(later, days, days=2)
    assert only['date'] == '2026-02-02' and only['predictability_score'] == 97


@pytest.mark.parametrize('missing', [[], [None]])
def test_short_temperature_columns_keep_the_last_day_in_the_window(missing):
    from services.daily_weather_forecast import merge_daily_forecasts, normalize_openmeteo_days

    days = normalize_openmeteo_days({
        'time': ['2026-02-01', '2026-02-02'],
        'temperature_2m_max': [25] + missing, 'temperature_2m_min': [15, 11],
    }, 2)
    assert [row['temperature_mean'] for row in days] == [20, None]
    later = [{'date': '2026-02-03', 'temperature_mean': 0}]
    only, = merge_daily_forecasts(later, days, days=2)
    assert only['date'] == '2026-02-01'


def test_mean_remains_usable_when_reported_extremes_are_inverted():
    from services.daily_weather_forecast import merge_daily_forecasts

    day, = merge_daily_forecasts([{
        'date': '2026-02-01', 'temperature_mean': 20,
        'temperature_max': 15, 'temperature_min': 25,
    }], [])
    assert day['temperature_ensemble_mean'] == 20
    assert day['temperature_max'] is None and day['temperature_min'] is None

# -*- coding: utf-8 -*-
"""公共天气产品的取回、逐项核验、时段对齐和站内天气提示。"""
import logging
import math
import os
import requests
from datetime import timedelta
from email.utils import format_datetime, parsedate_to_datetime
import re
import time
from urllib.parse import urlsplit
from flask import current_app, has_app_context
from core.constants import DEFAULT_CITY_LABEL
from services.external_api import record_external_api_timing as _record_external_api_timing
from services.qweather_auth import (
    QWeatherAuthError,
    get_qweather_request_headers,
    invalidate_qweather_token,
    is_qweather_configured,
)
from services.qweather_budget import reserve_qweather_request
from core.time_utils import today_local, utcnow
from core.heat_inputs import (
    COLD_DAY_C, HOT_DAY_C, LOCAL, daily_extremes, measurement, observed_temperature, parse_stamp, recent, wind_speed_ms,
)
from core.hourly_reference_points import POINTS
from core.provider_flags import valid_source_flags
from services.weather_alerts import safe_public_text
from core.weather_evidence import (
    forecast_provenance, grid_at_point, om_daily, om_has_units, om_time, point_hash, point_identity,
    qweather_air, qweather_daily,
)
from core.weather import (
    is_air_quality_available,
    get_fallback_weather_data,
    normalize_hourly_series,
)


def _provider_payload(data, source):
    """仅接收来源一致的产品。防止把代理层的失败、演示或陈旧标志洗成正常数据。"""
    return (
        valid_source_flags(data, source)
        and data.get('temperature_unit', '°C') == '°C'
        and (source != 'QWeather' or data.get('unit', 'm') == 'm')
    )


def _short_weather_text(raw):
    """仅投影简短天气描述，拒绝异常正文或联系方式。"""
    if (not isinstance(raw, str) or not 1 <= len(raw) <= 32
            or not re.fullmatch(r'[\u4e00-\u9fffA-Za-z -]+', raw) or not safe_public_text(raw)):
        return None
    text = raw.strip()
    return None if text.lower() in {'未知', 'unknown', 'none', '--'} else text


def _clock_text(raw):
    """日出、日落仅用于展示，保留缺测。"""
    return raw if isinstance(raw, str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', raw) else ''


def _valid_om_response(response, received):
    """用 HTTP 时间识别明显过期的中间缓存。不把响应日期当模式发布时间。"""
    try:
        headers = response.headers
        content_type = headers.get('Content-Type', '').partition(';')[0].strip().lower()
        age = headers.get('Age', '0')
        if (response.status_code != 200 or content_type != 'application/json'
                or 'Warning' in headers or not isinstance(age, str) or not re.fullmatch(r'[0-9]{1,6}', age)
                or int(age) >= 300):
            return False
        raw_date = headers.get('Date', '')
        date = parsedate_to_datetime(raw_date)
        if date.utcoffset() != timedelta(0) or received.utcoffset() is None:
            return False
        # 邮件日期解析器容许尾随文字，故还要核对完整的 UTC 日期。
        return (raw_date in (format_datetime(date, usegmt=True), format_datetime(date))
                and abs((received - date).total_seconds()) < 300)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False


def _om_query(point, fields, metric):
    """只查询已选公共参考点。同一响应共享一次取回时钟，和模式有效时刻分开。"""
    lon, lat = point
    params = {
        'latitude': lat, 'longitude': lon, 'cell_selection': 'land',
        'timezone': 'Asia/Shanghai', 'timeformat': 'iso8601', 'temperature_unit': 'celsius',
        **fields,
    }
    started = utcnow()
    tick = time.perf_counter()
    response = requests.get(
        'https://api.open-meteo.com/v1/forecast', params=params,
        headers={'Accept': 'application/json', 'Cache-Control': 'no-cache'},
        timeout=(3, 7), allow_redirects=False,
    )
    received = utcnow()
    _record_external_api_timing(metric, (time.perf_counter() - tick) * 1000, response.status_code)
    if (received < started or not _valid_om_response(response, received)):
        raise ValueError('openmeteo_unverified_response')
    data = response.json()
    if (not _provider_payload(data, 'Open-Meteo')
            or any(type(data.get(k)) not in (int, float) for k in ('latitude', 'longitude'))
            or not grid_at_point(data, f'{lon},{lat}')
            or data.get('timezone') != 'Asia/Shanghai' or type(data.get('utc_offset_seconds')) is not int
            or data['utc_offset_seconds'] != 28800):
        raise ValueError('openmeteo_unverified_grid')
    return data, started, received


_WMO_TEXT = {
    0: '晴', 1: '晴', 2: '多云', 3: '阴',
    45: '雾', 48: '雾凇', 51: '弱毛毛雨', 53: '毛毛雨', 55: '强毛毛雨',
    56: '冻毛毛雨', 57: '强冻毛毛雨', 61: '小雨', 63: '中雨', 65: '大雨',
    66: '冻雨', 67: '强冻雨', 71: '小雪', 73: '中雪', 75: '大雪', 77: '米雪',
    80: '弱阵雨', 81: '阵雨', 82: '强阵雨', 85: '阵雪', 86: '强阵雪',
    95: '雷阵雨', 96: '雷雨夹冰雹', 99: '雷雨夹强冰雹'
}

_RAIN_POP = 40.0
_RAIN_UNITS = {'temperature': '°C', 'precipitation_probability': '%', 'precipitation_mm': 'mm'}


def _rain_summary(timeline):
    """只由逐小时数值确定峰值和连续降水概率窗口。服务和接口共用这一口径。"""
    windows = []
    for row in timeline:
        probability = row['precipitation_probability']
        row['risk_level'] = '高' if probability >= 70 else '中' if probability >= _RAIN_POP else '低'
        if probability < _RAIN_POP:
            continue
        if windows and windows[-1]['end_time'] == row['time']:
            windows[-1]['end_time'] = row['end']
            windows[-1]['max_probability'] = max(windows[-1]['max_probability'], probability)
        else:
            windows.append({'start_time': row['time'], 'end_time': row['end'], 'max_probability': probability})
    return {
        'rain_probability_threshold': _RAIN_POP, 'risk_level_kind': 'hourly_precipitation_probability',
        'timeline': timeline, 'peak': max(timeline, key=lambda v: v['precipitation_probability']),
        'rain_window': windows[0] if windows else None, 'rain_windows': windows,
        'replay': {'frame_interval_minutes': 60, 'total_frames': len(timeline)},
    }


def nowcast_for_display(raw, hours, point, now):
    """在响应边界重新核验取回时间和连续性。只回传公开点白名单字段，重建所有汇总。"""
    if (type(hours) is not int or not 1 <= hours <= 24 or not point_hash(point)
            or not point_identity(raw, point)
            or not _provider_payload(raw, 'Open-Meteo') or raw.get('available') is not True
            or raw.get('source') != 'Open-Meteo' or raw.get('product') != 'hourly_forecast'
            or raw.get('weather_point_hash') != point_hash(point) or raw.get('location') != DEFAULT_CITY_LABEL
            or raw.get('issued_at') is not None or raw.get('update_time_kind') != 'retrieved'
            or raw.get('timezone') != 'Asia/Shanghai' or raw.get('units') != _RAIN_UNITS
            or not isinstance(raw.get('timeline'), list) or len(raw['timeline']) != hours):
        return None
    lon, lat = raw.get('grid_longitude'), raw.get('grid_latitude')
    if (type(lon) not in (float, int) or type(lat) not in (float, int)
            or not grid_at_point({'longitude': lon, 'latitude': lat}, point)):
        return None
    started, fetched, expires = [parse_stamp(raw.get(k)) for k in ('started_at', 'fetched_at', 'expires_at')]
    now = parse_stamp(now)
    if (not started or not fetched or not expires or not now or not started <= fetched <= now < expires
            or parse_stamp(raw.get('generated_at')) != fetched or expires - fetched > timedelta(minutes=30)):
        return None
    hour = timedelta(hours=1)
    origin = started.astimezone(LOCAL).replace(minute=0, second=0, microsecond=0)
    if expires > origin + hour:
        return None
    timeline = []
    for i, row in enumerate(raw['timeline']):
        tick = origin + i * hour
        if (not _provider_payload(row, 'Open-Meteo') or not point_identity(row, point)
                or parse_stamp(row.get('time')) != tick or parse_stamp(row.get('end')) != tick + hour
                or parse_stamp(row.get('condition_time')) != tick + hour):
            return None
        prob = row.get('precipitation_probability')
        if type(prob) not in (float, int) or measurement(prob, 0, 100) is None:
            return None
        condition = row.get('condition')
        timeline.append({
            'time': tick.isoformat(), 'end': (tick + hour).isoformat(),
            'precipitation_probability': prob,
            'precipitation_mm': measurement(row.get('precipitation_mm'), 0, 1000),
            'temperature': measurement(row.get('temperature')),
            'condition': condition if isinstance(condition, str) and condition in _WMO_TEXT.values() else None,
            'condition_time': (tick + hour).isoformat(),
        })
    return {
        'available': True, 'source': 'Open-Meteo', 'product': 'hourly_forecast',
        'location': DEFAULT_CITY_LABEL, 'weather_point_hash': point_hash(point),
        'grid_latitude': lat, 'grid_longitude': lon,
        'issued_at': None, 'started_at': started.astimezone(LOCAL).isoformat(),
        'fetched_at': fetched.astimezone(LOCAL).isoformat(), 'generated_at': fetched.astimezone(LOCAL).isoformat(),
        'expires_at': expires.astimezone(LOCAL).isoformat(),
        'update_time_kind': 'retrieved', 'timezone': 'Asia/Shanghai',
        'units': dict(_RAIN_UNITS), **_rain_summary(timeline),
    }


class WeatherService:
    """天气服务类"""
    
    def __init__(self):
        self.qweather_auth_mode = 'api_key'
        self.qweather_key = None
        self.qweather_jwt_kid = None
        self.qweather_jwt_project_id = None
        self.qweather_jwt_private_key_path = None
        self.api_base_url = None
        self.default_location = '116.20,29.27'  # 都昌县
        self.canonical_location = self.default_location
        self.use_openmeteo_fallback = True  # 启用Open-Meteo备用API
        self._hourly_24h_cache = {}
        self._hourly_24h_cache_ttl_seconds = 1800

        self._load_config()

    def _load_config(self):
        app_config = {}
        if has_app_context():
            try:
                app_config = current_app.config
            except Exception:
                app_config = {}

        configured_auth_mode = app_config.get('QWEATHER_AUTH_MODE')
        if configured_auth_mode is None:
            configured_auth_mode = os.getenv('QWEATHER_AUTH_MODE', 'api_key')
        self.qweather_auth_mode = str(configured_auth_mode or 'api_key').strip().lower()
        self.qweather_key = app_config.get('QWEATHER_KEY') or os.getenv('QWEATHER_KEY')
        self.qweather_jwt_kid = (
            app_config.get('QWEATHER_JWT_KID')
            or os.getenv('QWEATHER_JWT_KID')
        )
        self.qweather_jwt_project_id = (
            app_config.get('QWEATHER_JWT_PROJECT_ID')
            or os.getenv('QWEATHER_JWT_PROJECT_ID')
        )
        self.qweather_jwt_private_key_path = (
            app_config.get('QWEATHER_JWT_PRIVATE_KEY_PATH')
            or os.getenv('QWEATHER_JWT_PRIVATE_KEY_PATH')
        )
        configured_api_base = app_config.get('QWEATHER_API_BASE')
        if configured_api_base is None:
            configured_api_base = os.getenv('QWEATHER_API_BASE')
        self.api_base_url = (configured_api_base or '').strip()
        self.default_location = (
            app_config.get('DEFAULT_LOCATION')
            or os.getenv('DEFAULT_LOCATION', self.default_location)
        )
        self.canonical_location = (
            app_config.get('QWEATHER_CANONICAL_LOCATION')
            or os.getenv('QWEATHER_CANONICAL_LOCATION')
            or self.default_location
        )

    def _qweather_auth_config(self):
        """返回当前实例的认证配置，不包含任何日志输出。"""
        mode = str(self.qweather_auth_mode or '').strip().lower()
        # 旧密钥仍在环境里时，显式禁用也必须生效。
        if mode not in {'api_key', 'jwt', 'disabled'}:
            mode = 'disabled'
        return {
            'QWEATHER_AUTH_MODE': mode,
            'QWEATHER_KEY': self.qweather_key,
            'QWEATHER_JWT_KID': self.qweather_jwt_kid,
            'QWEATHER_JWT_PROJECT_ID': self.qweather_jwt_project_id,
            'QWEATHER_JWT_PRIVATE_KEY_PATH': self.qweather_jwt_private_key_path,
        }

    def _qweather_is_configured(self):
        return bool(self.api_base_url) and is_qweather_configured(self._qweather_auth_config())

    def _qweather_headers(self):
        """生成单一认证请求头，并在预占额度前完成签名与 Host 校验。"""
        return get_qweather_request_headers(
            self._qweather_auth_config(),
            api_base=self.api_base_url,
        )
    
    def _get_location(self, city):
        """保留旧参数，仅取配置的公共天气点。住址、用户传入的坐标不参与外部请求。"""
        return str(self.canonical_location or self.default_location or '').strip()

    def _parse_lon_lat(self, location: str):
        """解析经纬度，拒绝数值溢出和非数值文本。"""
        if type(location) is not str or location.count(',') != 1:
            return None
        raw_lon, raw_lat = location.split(',')
        lon, lat = measurement(raw_lon.strip(), -180, 180), measurement(raw_lat.strip(), -90, 90)
        return (lon, lat) if lon is not None and lat is not None else None

    def _get_fallback_weather(self, city, logger=None):
        """实况来源依次尝试，用尽后返回无数值的状态。"""
        logger = logger or logging.getLogger(__name__)
        if self.use_openmeteo_fallback:
            logger.info("尝试使用Open-Meteo备用API...")
            openmeteo_result = self._get_openmeteo_weather(city)
            if _provider_payload(openmeteo_result, 'Open-Meteo') and openmeteo_result.get('data_source') == 'Open-Meteo':
                return openmeteo_result

        logger.error("实况来源暂不可用")
        return self._get_mock_weather()
    
    def get_current_weather(self, city="都昌", include_hourly_24h=False):
        """
        获取公共点当前天气，依次尝试和风天气、Open-Meteo。
        """
        logger = logging.getLogger(__name__)
        # 尝试调用和风天气 API
        if self._qweather_is_configured() and self._get_location(city):
            try:
                # 获取城市location
                location = self._get_location(city)
                
                # 调用实况天气API
                weather_url = f"{self.api_base_url}/weather/now"
                weather_params = {
                    'location': location
                }

                headers = self._qweather_headers()
                if not reserve_qweather_request('weather_now'):
                    logger.warning("和风天气月度额度保护：跳过实况请求并使用备用源")
                    return self._get_fallback_weather(city, logger)
                start_ts = time.perf_counter()
                weather_response = requests.get(
                    weather_url,
                    params=weather_params,
                    headers=headers,
                    timeout=10, allow_redirects=False,
                )
                _record_external_api_timing('qweather_now', (time.perf_counter() - start_ts) * 1000, weather_response.status_code)
                
                # 检查HTTP状态码
                if weather_response.status_code != 200:
                    if weather_response.status_code == 401:
                        invalidate_qweather_token()
                    logger.warning("API HTTP状态码: %s，尝试备用API", weather_response.status_code)
                    return self._get_fallback_weather(city, logger)
                
                try:
                    weather_data = weather_response.json()
                except Exception as json_error:
                    logger.warning("JSON解析失败: %s，尝试备用API", type(json_error).__name__)
                    return self._get_fallback_weather(city, logger)
                
                # 检查返回状态
                if not _provider_payload(weather_data, 'QWeather'):
                    return self._get_fallback_weather(city, logger)
                code = weather_data.get('code')
                if code != '200':
                    if str(code) == '401':
                        invalidate_qweather_token()
                    if code is None:
                        logger.warning("和风天气API响应格式异常，尝试备用API")
                    else:
                        logger.warning("和风天气调用异常，尝试备用来源")
                    return self._get_fallback_weather(city, logger)
                
                # 解析天气数据
                now = weather_data.get('now')
                if not _provider_payload(now, 'QWeather'):
                    logger.warning("和风天气API缺少实况字段，尝试备用API")
                    return self._get_fallback_weather(city, logger)
                observed = parse_stamp(now.get('obsTime'))
                if not recent(observed, utcnow()):
                    logger.warning("和风天气API缺少有效 obsTime，尝试备用API")
                    return self._get_fallback_weather(city, logger)
                observed_at = observed.isoformat()
                temp_val = self._bounded_float(now.get('temp'), -90.0, 60.0)
                humidity_val = self._bounded_float(now.get('humidity'), 0.0, 100.0)
                if temp_val is None:
                    logger.warning("和风天气缺实况气温，尝试备用来源")
                    return self._get_fallback_weather(city, logger)
                wind = (measurement(now.get('windSpeed'), 0, 150)
                        if now.get('wind_speed_unit', 'km/h') == 'km/h' else None)
                result = {
                    'temperature': temp_val, 'temperature_unit': '°C',
                    # 优先使用真实日极值，必要时回退到小时序列推导
                    'temperature_max': None,
                    'temperature_min': None,
                    'temperature_estimated': True,
                    'temperature_range_source': 'unavailable',
                    'temperature_range_confidence': 'none',
                    'hourly_series': [],
                    'hourly_temps': None,
                    'hourly_mode': 'unavailable_24h',
                    'humidity': humidity_val,
                    'pressure': self._bounded_float(now.get('pressure'), 800.0, 1100.0),
                    'weather_condition': _short_weather_text(now.get('text')),
                    'wind_speed': wind, 'wind_speed_unit': 'km/h',
                    'wind_speed_ms': wind / 3.6 if wind is not None else None,
                    'weather_point_hash': point_hash(location),
                    'wind_dir': _short_weather_text(now.get('windDir')) or '',
                    'feels_like': self._bounded_float(now.get('feelsLike'), -110, 100),
                    'pm25': None,
                    'aqi': None,
                    'air_quality_available': False,
                    'air_observed_at': None,
                    'location': DEFAULT_CITY_LABEL,
                    'update_time': now.get('obsTime'),
                    'observed_at': observed_at,
                    'quality_version': 1,
                    'is_mock': False,
                    'data_source': 'QWeather'
                }

                extremes = self._resolve_qweather_current_temperature_range(location)
                if _provider_payload(extremes, 'QWeather'):
                    result.update(extremes)

                if include_hourly_24h and not self._get_cached_hourly_24h(location):
                    # 小时预测失败只影响时段对照，不得覆盖有效的单点实况。
                    self.get_qweather_hourly_24h(city, use_cache=False)
                hourly_snapshot = self._get_cached_hourly_24h(location)
                if hourly_snapshot:
                    result['hourly_series'] = [dict(row) for row in hourly_snapshot.get('hourly_series', [])]
                    result['hourly_temps'] = (
                        list(hourly_snapshot['hourly_temps'])
                        if hourly_snapshot.get('hourly_temps') is not None
                        else None
                    )
                    result['hourly_mode'] = hourly_snapshot.get('hourly_mode', 'unavailable_24h')
                
                # 空气质量失败不影响实时天气主链路；v1 接口优先，并尽量保留观测时刻。
                air_quality = self._get_qweather_air_quality(location, logger)
                if _provider_payload(air_quality, 'QWeather'):
                    result.update(air_quality)
                
                logger.info("已收到公共点天气实况")
                return result
                    
            except QWeatherAuthError as auth_error:
                logger.warning("和风天气认证失败: %s，尝试备用API", type(auth_error).__name__)
            except requests.exceptions.Timeout:
                logger.warning("和风天气API请求超时，尝试备用API")
            except requests.exceptions.ConnectionError:
                logger.warning("网络连接失败，尝试备用API")
            except requests.exceptions.RequestException as e:
                logger.warning("和风天气API请求异常: %s，尝试备用API", type(e).__name__)
            except Exception as e:
                logger.warning("和风天气API调用失败: %s，尝试备用API", type(e).__name__)
        else:
            logger.warning("未配置和风天气API，尝试备用API")
        
        return self._get_fallback_weather(city, logger)
    
    def _get_error_message(self, code):
        """获取错误码对应的说明"""
        error_codes = {
            '400': '请求错误',
            '401': 'API认证无效或过期',
            '402': '超过访问次数限制',
            '403': '无访问权限',
            '404': '查询的数据不存在',
            '500': '服务器内部错误',
            '204': '请求成功，但无数据返回'
        }
        return error_codes.get(str(code), f'未知错误(代码:{code})')

    def _get_qweather_air_quality(self, location, logger=None):
        """调用新版空气质量接口，返回本地标准 AQI 与 PM2.5。"""
        logger = logger or logging.getLogger(__name__)
        coordinates = self._parse_lon_lat(location)
        if not coordinates:
            logger.debug("空气质量 v1 需要经纬度，当前 location 无法解析")
            return {}

        parsed_base = urlsplit(self.api_base_url or '')
        if parsed_base.scheme not in {'http', 'https'} or not parsed_base.netloc:
            logger.debug("空气质量 v1 缺少有效 API Host")
            return {}

        lon, lat = coordinates
        api_origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
        air_url = f"{api_origin}/airquality/v1/current/{lat:.2f}/{lon:.2f}"

        try:
            headers = self._qweather_headers()
            if not reserve_qweather_request('airquality_v1_current'):
                logger.debug("和风天气月度额度保护：跳过空气质量请求")
                return {}
            start_ts = time.perf_counter()
            response = requests.get(
                air_url,
                params={'lang': 'zh'},
                headers=headers,
                timeout=10, allow_redirects=False,
            )
            _record_external_api_timing(
                'qweather_air_v1',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code,
            )
            if response.status_code != 200:
                if response.status_code == 401:
                    invalidate_qweather_token()
                logger.debug("空气质量 v1 HTTP 状态码: %s", response.status_code)
                return {}

            payload = response.json()
            if not isinstance(payload, dict):
                return {}

            if (not _provider_payload(payload, 'QWeather') or any(
                    not isinstance(payload.get(field), list)
                    or any(not _provider_payload(item, 'QWeather') for item in payload[field])
                    for field in ('indexes', 'pollutants'))):
                return {}
            return qweather_air(payload, utcnow())
        except requests.exceptions.Timeout:
            logger.debug("空气质量 v1 请求超时")
        except requests.exceptions.ConnectionError:
            logger.debug("空气质量 v1 网络连接失败")
        except requests.exceptions.RequestException as air_error:
            logger.debug("空气质量 v1 请求失败: %s", type(air_error).__name__)
        except Exception as air_error:
            logger.debug("空气质量 v1 解析失败: %s", type(air_error).__name__)
        return {}
    
    def _get_openmeteo_weather(self, city="都昌"):
        """当前模型格点、日预报和未来小时共享一次查询。只用响应声明的数值单位。"""
        logger = logging.getLogger(__name__)
        location = self._get_location(city)
        parsed = self._parse_lon_lat(location)
        if not parsed:
            return None
        try:
            data, _, fetched = _om_query(parsed, {
                'current': 'temperature_2m,relative_humidity_2m,surface_pressure,weather_code,wind_speed_10m',
                'daily': 'temperature_2m_max,temperature_2m_min',
                'hourly': 'temperature_2m,relative_humidity_2m,wind_speed_10m,precipitation_probability',
                'forecast_days': 2, 'wind_speed_unit': 'kmh',
            }, 'openmeteo_now')
            if (not om_has_units(data, 'current', 'temperature_2m')
                    or not _provider_payload(data.get('current'), 'Open-Meteo')):
                return None
            current = data['current']
            observed = om_time(current.get('time'))
            raw_temp = current.get('temperature_2m')
            temp = measurement(raw_temp) if type(raw_temp) in (int, float) else None
            if temp is None or not recent(observed, fetched):
                return None

            def quantity(key, lower, upper):
                if not om_has_units(data, 'current', key):
                    return None
                raw = current.get(key)
                return measurement(raw, lower, upper) if type(raw) in (int, float) else None

            wind = quantity('wind_speed_10m', 0, 150)
            code = self._parse_wmo_code(quantity('weather_code', 0, 99))
            rows = (normalize_hourly_series(data, at=fetched)
                    if _provider_payload(data.get('hourly'), 'Open-Meteo') else [])
            result = {
                **get_fallback_weather_data(),
                'is_mock': False, 'data_tier': 'model', 'fetched_at': fetched.isoformat(), 'data_source': 'Open-Meteo',
                'location': DEFAULT_CITY_LABEL, 'weather_point_hash': point_hash(location),
                'update_time': observed.isoformat(), 'observed_at': observed.isoformat(),
                'grid_latitude': data['latitude'], 'grid_longitude': data['longitude'],
                'observed_at_kind': 'model_valid_time', 'quality_version': 1,
                'temperature': temp, 'temperature_unit': '°C', 'humidity': quantity('relative_humidity_2m', 0, 100),
                'pressure': quantity('surface_pressure', 800, 1100),
                'weather_condition': (self._weather_code_to_text(code)
                                      if code is not None and self._weather_code_to_text(code) != '未知' else None),
                'wind_speed': wind, 'wind_speed_unit': 'km/h',
                'wind_speed_ms': wind / 3.6 if wind is not None else None,
                'temperature_estimated': True, 'temperature_range_source': 'unavailable',
                'temperature_range_confidence': 'none',
                'hourly_series': rows,
                'hourly_temps': [r['temperature'] for r in rows] if len(rows) == 24 else None,
                'hourly_mode': ('openmeteo_24h' if len(rows) == 24
                                else 'partial_24h' if rows else 'unavailable_24h'),
            }
            daily = om_daily(data, fetched) if _provider_payload(data.get('daily'), 'Open-Meteo') else {}
            result.update(daily or self._hour_range(rows))
            return result
        except (requests.RequestException, ValueError, TypeError, KeyError, OverflowError, RecursionError, OSError) as exc:
            logger.warning("Open-Meteo 气温暂缺 (%s)", type(exc).__name__)
            return None

    def _weather_code_to_text(self, weather_code):
        """Open-Meteo 天气代码转中文描述"""
        code = self._parse_wmo_code(weather_code)
        if code is None:
            return '未知'
        return _WMO_TEXT.get(code, '未知')

    def _parse_wmo_code(self, value):
        """WMO weather_code 必须是有限整数，拒绝小数被 int 静默截断。"""
        if isinstance(value, bool):
            return None
        parsed = self._safe_float(value)
        if parsed is None or not parsed.is_integer():
            return None
        code = int(parsed)
        if not 0 <= code <= 99:
            return None
        return code

    def _safe_float(self, value, default=None):
        if isinstance(value, bool):
            return default
        try:
            parsed = float(value)
        except Exception:
            return default
        return parsed if math.isfinite(parsed) else default

    def _bounded_float(self, value, lower, upper):
        """解析有限数值并拒绝明显越界的上游数据。"""
        return measurement(value, lower, upper)

    def _temperature_range_confidence(self, sample_count):
        """按样本点数量评估温差推导置信度。"""
        count = int(sample_count or 0)
        if count >= 18:
            return 'high'
        if count >= 12:
            return 'medium'
        if count >= 4:
            return 'low'
        return 'none'

    def _derive_temperature_range(self, samples):
        """从温度样本推导 tmax/tmin（样本过少时返回 unavailable）。"""
        temps = []
        for value in samples or []:
            parsed = self._bounded_float(value, -90.0, 60.0)
            if parsed is not None:
                temps.append(parsed)
        if len(temps) < 4:
            return None, None, 'none'
        tmax = max(temps)
        tmin = min(temps)
        if tmin > tmax:
            tmax, tmin = tmin, tmax
        return tmax, tmin, self._temperature_range_confidence(len(temps))

    def _get_cached_hourly_24h(self, location):
        """读取未过期的逐小时 24h 标准化缓存（仅用于同一位置作息暴露调制）。"""
        entry = (getattr(self, '_hourly_24h_cache', None) or {}).get(location)
        if not isinstance(entry, dict):
            return None
        cached_at = entry.get('cached_at')
        ttl = getattr(self, '_hourly_24h_cache_ttl_seconds', 1800)
        if type(cached_at) not in (int, float) or not 0 <= time.monotonic() - cached_at <= ttl:
            return None
        if entry.get('weather_point_hash') != point_hash(location):
            return None
        # 只保留空结果的退避效果，不把失败条目中可能夹带的数值交给调用方。
        if entry.get('available') is False and entry.get('hourly_series') == []:
            return self._hourly_snapshot(location, [], cached_at)
        if (not _provider_payload(entry, 'QWeather') or entry.get('available') is not True
                or entry.get('source') != 'QWeather'):
            return None
        rows = normalize_hourly_series(entry.get('hourly_series'), at=utcnow())
        if not rows or rows[0]['data_source'] != 'QWeather':
            return None
        return self._hourly_snapshot(location, rows, cached_at)

    def _cache_qweather_hourly_payload(self, location, payload):
        """使用 core.weather.normalize_hourly_series 标准化并缓存 /weather/24h 序列。"""
        if not hasattr(self, '_hourly_24h_cache') or not isinstance(self._hourly_24h_cache, dict):
            self._hourly_24h_cache = {}
        series = normalize_hourly_series(payload, at=utcnow()) if _provider_payload(payload, 'QWeather') else []
        if series and series[0]['data_source'] != 'QWeather':
            series = []
        snapshot = self._hourly_snapshot(location, series, time.monotonic())
        self._hourly_24h_cache[location] = snapshot
        return snapshot

    @staticmethod
    def _hourly_snapshot(location, series, cached_at):
        """从已核验的序列重建摘要，防止旧的温度列表绕过逐行核验。"""
        if len(series) == 24:
            hourly_mode = 'qweather_24h'
            hourly_temps = [item['temperature'] for item in series]
        elif series:
            hourly_mode = 'partial_24h'
            hourly_temps = None
        else:
            hourly_mode = 'unavailable_24h'
            hourly_temps = None
        return {
            'available': bool(series),
            'weather_point_hash': point_hash(location),
            'hourly_series': series,
            'hourly_temps': hourly_temps,
            'hourly_mode': hourly_mode,
            'source': 'QWeather' if series else None,
            'cached_at': cached_at,
        }

    def _fetch_qweather_hourly_24h_payload(self, location):
        """请求和风 /weather/24h 原始响应（保持认证在预算预占之前）。"""
        logger = logging.getLogger(__name__)
        if not location or not self._qweather_is_configured():
            return None
        try:
            hourly_url = f"{self.api_base_url}/weather/24h"
            hourly_params = {
                'location': location
            }
            headers = self._qweather_headers()
            if not reserve_qweather_request('weather_24h_current_range'):
                return None
            start_ts = time.perf_counter()
            response = requests.get(
                hourly_url,
                params=hourly_params,
                headers=headers,
                timeout=10, allow_redirects=False,
            )
            _record_external_api_timing(
                'qweather_hourly_for_now',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code
            )
            if response.status_code != 200:
                if response.status_code == 401:
                    invalidate_qweather_token()
                return None
            payload = response.json()
            if not isinstance(payload, dict) or payload.get('code') != '200':
                if isinstance(payload, dict) and str(payload.get('code')) == '401':
                    invalidate_qweather_token()
                return None
            return payload
        except Exception as exc:
            logger.debug("获取和风 hourly 24h 失败: %s", type(exc).__name__)
            return None

    def get_qweather_hourly_24h(self, city="都昌", *, use_cache=True):
        """获取并缓存和风 24 小时标准化逐小时序列；缺 24h 时显式标 unavailable_24h。"""
        location = self._get_location(city)
        snapshot = self._get_cached_hourly_24h(location) if use_cache else None
        if snapshot is None:
            snapshot = self._cache_qweather_hourly_payload(location, self._fetch_qweather_hourly_24h_payload(location))
        return {
            'available': snapshot['available'], 'weather_point_hash': snapshot['weather_point_hash'],
            'hourly_series': [dict(r) for r in snapshot['hourly_series']],
            'hourly_temps': list(snapshot['hourly_temps']) if snapshot['hourly_temps'] is not None else None,
            'hourly_mode': snapshot['hourly_mode'], 'source': snapshot['source'],
        }

    def _hour_range(self, rows):
        """仅提供同日可见时段范围，保留完整时间轴，不能当作全天高低温。"""
        rows = normalize_hourly_series(rows, at=utcnow())
        today = today_local().isoformat()
        samples = [[item['time'], item['temperature']] for item in rows if item['time'][:10] == today]
        high, low, confidence = self._derive_temperature_range([value for _, value in samples])
        if high is None:
            return {}
        return dict(
            temperature_max=high, temperature_min=low, temperature_estimated=True,
            temperature_range_source='hourly', temperature_range_confidence=confidence,
            temperature_range_date=today, temperature_range_updated_at=rows[0]['update_time'],
            temperature_range_time_kind=rows[0]['update_time_kind'], temperature_range_hours=samples,
        )

    def _get_qweather_hourly_extremes(self, location):
        snapshot = self._cache_qweather_hourly_payload(location, self._fetch_qweather_hourly_24h_payload(location))
        return self._hour_range(snapshot['hourly_series'])

    def _resolve_qweather_current_temperature_range(self, location):
        return self._get_qweather_today_extremes(location) or self._get_qweather_hourly_extremes(location)

    def _get_qweather_today_extremes(self, location):
        """获取和风当日最高/最低温（用于修正实况无日温差的问题）。"""
        logger = logging.getLogger(__name__)
        if not self._qweather_is_configured():
            return {}
        try:
            forecast_url = f"{self.api_base_url}/weather/7d"
            forecast_params = {
                'location': location
            }
            headers = self._qweather_headers()
            if not reserve_qweather_request('weather_7d_current_range'):
                return {}
            start_ts = time.perf_counter()
            response = requests.get(
                forecast_url,
                params=forecast_params,
                headers=headers,
                timeout=10, allow_redirects=False,
            )
            _record_external_api_timing(
                'qweather_daily_for_now',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code
            )
            if response.status_code != 200:
                if response.status_code == 401:
                    invalidate_qweather_token()
                return {}
            payload = response.json()
            if isinstance(payload, dict) and str(payload.get('code')) == '401':
                invalidate_qweather_token()
            if (not _provider_payload(payload, 'QWeather') or not isinstance(payload.get('daily'), list)
                    or not payload['daily'] or not _provider_payload(payload['daily'][0], 'QWeather')):
                return {}
            return qweather_daily(payload, utcnow())
        except Exception as exc:
            logger.debug("获取当日高低温失败（将回退估算）: %s", type(exc).__name__)
            return {}

    def _normalize_qweather_daily_entry(self, day):
        """将和风天气 daily 条目标准化为统一结构"""
        if not _provider_payload(day, 'QWeather'):
            return {}
        tmax = self._bounded_float(day.get('tempMax'), -90.0, 60.0)
        tmin = self._bounded_float(day.get('tempMin'), -90.0, 60.0)
        humidity = self._bounded_float(day.get('humidity'), 0.0, 100.0)
        temperature_mean = (tmax + tmin) / 2 if tmax is not None and tmin is not None else None
        return {
            'date': day.get('fxDate', ''),
            'temperature_max': tmax,
            'temperature_min': tmin,
            'temperature_mean': temperature_mean, 'temperature_mean_kind': 'midpoint',
            'condition': _short_weather_text(day.get('textDay')) or '',
            'condition_night': _short_weather_text(day.get('textNight')) or '',
            'humidity': humidity,
            'wind_dir': _short_weather_text(day.get('windDirDay')) or '',
            'wind_speed': (measurement(day.get('windSpeedDay'), 0, 150)
                           if day.get('wind_speed_unit', 'km/h') == 'km/h' else None),
            'wind_speed_unit': 'km/h', 'temperature_unit': '°C',
            'uv_index': measurement(day.get('uvIndex'), 0, 30),
            'sunrise': _clock_text(day.get('sunrise')),
            'sunset': _clock_text(day.get('sunset')),
            # 和风 Web API v7 日产品给出预计总降水量，未定义逐日降水概率。
            'precipitation_mm': (measurement(day.get('precip'), 0, 2000)
                                 if day.get('precipitation_unit', 'mm') == 'mm' else None),
            'precipitation_unit': 'mm',
            'precip_probability': None, 'precip_probability_unit': None, 'precip_probability_kind': None,
            'data_source': 'QWeather',
            'is_mock': False,
        }

    def get_qweather_daily_forecast(self, city="都昌", days=7):
        """只获取和风天气 7 日预报，不启用备用源或模拟数据。"""
        logger = logging.getLogger(__name__)
        meta = {'source': None}
        if type(days) is not int or not 1 <= days <= 7:
            meta['error'] = 'invalid_days'
            return {'success': False, 'daily': [], 'meta': meta}
        if not self._qweather_is_configured() or not self._get_location(city):
            meta['error'] = 'qweather_not_configured'
            logger.warning("和风天气预报未配置，跳过和风-only预报")
            return {'success': False, 'daily': [], 'meta': meta}

        location = self._get_location(city)
        meta['location'] = DEFAULT_CITY_LABEL
        meta['location_code'] = location
        try:
            forecast_url = f"{self.api_base_url}/weather/7d"
            forecast_params = {
                'location': location
            }
            headers = self._qweather_headers()
            if not reserve_qweather_request('weather_7d_forecast'):
                meta['error'] = 'qweather_budget_exhausted'
                return {'success': False, 'daily': [], 'meta': meta}
            start_ts = time.perf_counter()
            response = requests.get(
                forecast_url,
                params=forecast_params,
                headers=headers,
                timeout=10, allow_redirects=False,
            )
            _record_external_api_timing(
                'qweather_forecast_only',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code
            )
            if response.status_code != 200:
                if response.status_code == 401:
                    invalidate_qweather_token()
                meta['error'] = f'http_{response.status_code}'
                logger.warning("和风-only预报HTTP状态码: %s", response.status_code)
                return {'success': False, 'daily': [], 'meta': meta}

            try:
                payload = response.json()
            except Exception as exc:
                meta['error'] = 'invalid_json'
                logger.warning("和风-only预报JSON解析失败: %s", type(exc).__name__)
                return {'success': False, 'daily': [], 'meta': meta}

            if not _provider_payload(payload, 'QWeather'):
                meta['error'] = 'invalid_response'
                return {'success': False, 'daily': [], 'meta': meta}
            code = payload.get('code')
            if code != '200':
                if str(code) == '401':
                    invalidate_qweather_token()
                status = code if str(code) in {'204', '400', '401', '402', '403', '404', '500'} else 'unknown'
                meta['error'] = f'qweather_{status}'
                meta['error_message'] = self._get_error_message(status)
                logger.warning("和风日预报返回错误 %s", status)
                return {'success': False, 'daily': [], 'meta': meta}

            rows = payload.get('daily')
            if not isinstance(rows, list) or len(rows) < days:
                meta['error'] = 'qweather_data_incomplete'
                return {'success': False, 'daily': [], 'meta': meta}
            daily = [self._normalize_qweather_daily_entry(row) for row in rows[:days]]
            if not all(daily):
                meta['error'] = 'qweather_data_incomplete'
                return {'success': False, 'daily': [], 'meta': meta}
            batch = dict(forecast_point_hash=point_hash(location), update_time=payload.get('updateTime'),
                         update_time_kind='provider')
            for entry in daily:
                entry['forecast_date'] = entry.get('date')
                entry.update(batch)
            meta.update(batch)
            link = payload.get('fxLink')
            if (isinstance(link, str) and len(link) <= 220 and safe_public_text(link)
                    and re.fullmatch(r'https://www\.qweather\.com/(?:[a-z]{2}/)?weather/[\w.-]+\.html', link)):
                meta['fx_link'] = link
            # 日极值是必备字段。风、湿度和天气描述各自核验，缺一项不抹掉七天的气温。
            if len(daily) != days or not forecast_provenance(
                daily, dict(meta, source='QWeather'), 'QWeather', location, utcnow(),
            ):
                meta['error'] = 'qweather_data_incomplete'
                logger.warning("和风日预报未通过整组核验，收到 %s 行", len(daily))
                return {'success': False, 'daily': [], 'meta': meta}
            meta['source'] = 'QWeather'
            return {'success': True, 'daily': daily, 'meta': meta}
        except QWeatherAuthError as auth_error:
            meta['error'] = 'auth_error'
            logger.warning("和风-only预报认证失败: %s", type(auth_error).__name__)
        except requests.exceptions.Timeout:
            meta['error'] = 'timeout'
            logger.warning("和风-only预报请求超时")
        except requests.exceptions.ConnectionError:
            meta['error'] = 'connection_error'
            logger.warning("和风-only预报网络连接失败")
        except requests.exceptions.RequestException as exc:
            meta['error'] = 'request_exception'
            logger.warning("和风-only预报请求异常: %s", type(exc).__name__)
        except Exception as exc:
            meta['error'] = 'exception'
            logger.warning("和风-only预报调用失败: %s", type(exc).__name__)
        return {'success': False, 'daily': [], 'meta': meta}

    def _daily_point(self, reference_code):
        """乡镇只认公开闭码。县域日预报固定使用配置点，不把传入的城市或住址发给供应商。"""
        if reference_code is None:
            return self._get_location(DEFAULT_CITY_LABEL), DEFAULT_CITY_LABEL
        reference = POINTS.get(reference_code) if type(reference_code) is str else None
        if not reference:
            return None, None
        return f'{reference.lon},{reference.lat}', reference.name

    def _get_openmeteo_forecast(self, city="都昌", days=7, *, reference_code=None):
        """同时核对地点、单位、HTTP 时间、七日日期和每一日的天气范围。"""
        location, _ = self._daily_point(reference_code)
        point = self._parse_lon_lat(location)
        if not point or type(days) is not int or not 1 <= days <= 7:
            return []
        fields = ('temperature_2m_max', 'temperature_2m_min', 'precipitation_probability_max', 'weather_code')
        try:
            payload, started, fetched = _om_query(point, {
                'daily': ','.join(fields), 'forecast_days': days,
            }, 'openmeteo_forecast_daily')
            first_day = fetched.astimezone(LOCAL).date()
            daily = payload.get('daily')
            if started.astimezone(LOCAL).date() != first_day or not _provider_payload(daily, 'Open-Meteo'):
                return []
            # 可选列允许整列缺席或单元为空。有读数时必须核验单位、长度和数值，不能错位配对。
            required, optional = fields[:2], fields[2:]
            present = tuple(k for k in optional if daily.get(k) is not None)
            if (not om_has_units(payload, 'daily', *required, *present)
                    or any(not isinstance(daily.get(k), list) or len(daily[k]) != days
                           for k in ('time', *required, *present))):
                return []
            entries = []
            for i in range(days):
                date = (first_day + timedelta(days=i)).isoformat()
                if (daily['time'][i] != date or any(type(daily[key][i]) not in (int, float) for key in required)
                        or any(daily[k][i] is not None and type(daily[k][i]) not in (int, float) for k in present)):
                    return []
                high = measurement(daily['temperature_2m_max'][i])
                low = measurement(daily['temperature_2m_min'][i])
                raw_pop, raw_code = (daily[k][i] if k in present else None for k in optional)
                pop = measurement(raw_pop, 0, 100)
                condition = self._weather_code_to_text(raw_code) if raw_code is not None else None
                if (low is None or high is None or low > high
                        or (raw_pop is not None and pop is None) or condition == '未知'):
                    return []
                entries.append({
                    'date': date, 'forecast_date': date, 'forecast_point_hash': point_hash(location),
                    'grid_latitude': payload['latitude'], 'grid_longitude': payload['longitude'],
                    'update_time': fetched.isoformat(), 'update_time_kind': 'retrieved',
                    'temperature_max': high, 'temperature_min': low, 'temperature_unit': '°C',
                    'temperature_mean': (high + low) / 2, 'temperature_mean_kind': 'midpoint',
                    'condition': condition, 'condition_night': None,
                    'humidity': None, 'wind_dir': '', 'wind_speed': None, 'wind_speed_unit': None,
                    'uv_index': '', 'sunrise': '', 'sunset': '',
                    'precip_probability': pop, 'precip_probability_unit': '%',
                    'precip_probability_kind': 'hourly_max', 'precipitation_mm': None, 'precipitation_unit': None,
                    'data_source': 'Open-Meteo', 'is_mock': False,
                })
            return entries
        except (requests.RequestException, ValueError, TypeError, OverflowError, RecursionError, OSError) as exc:
            logging.getLogger(__name__).warning("日预报暂缺 (%s)", type(exc).__name__)
            return []

    def get_openmeteo_daily_forecast(self, city="都昌", days=7, *, reference_code=None):
        """公共参考点与网格位置分别保留。禁止串点、补齐缺日或把抓取时刻当作模式起报。"""
        location, name = self._daily_point(reference_code)
        meta = {'source': None, 'location': name, 'location_code': location}
        if not location or type(days) is not int or not 1 <= days <= 7:
            meta['error'] = 'invalid_reference' if not location else 'invalid_days'
            return {'success': False, 'daily': [], 'meta': meta}
        if reference_code is not None:
            meta['reference_code'] = reference_code
        daily = self._get_openmeteo_forecast(city, days=days, reference_code=reference_code)
        if len(daily) != days:
            meta['error'] = 'openmeteo_data_incomplete'
            return {'success': False, 'daily': [], 'meta': meta}
        meta.update(source='Open-Meteo', update_time=daily[0].get('update_time'),
                    forecast_point_hash=point_hash(location), update_time_kind='retrieved')
        if not forecast_provenance(daily, meta, 'Open-Meteo', location, utcnow()):
            return {'success': False, 'daily': [], 'meta': {'source': None, 'error': 'openmeteo_invalid_batch'}}
        return {'success': True, 'daily': daily, 'meta': meta}

    def _merge_multimodel_forecast(self, qweather_forecast, openmeteo_forecast, days=7):
        """旧入口仅对照两个完整同点批次。两条预报的分歧无法代表误差分布。"""
        if type(days) is not int or not 1 <= days <= 7:
            return []
        point, at = self._get_location(DEFAULT_CITY_LABEL), utcnow()
        for rows, source in ((qweather_forecast, 'QWeather'), (openmeteo_forecast, 'Open-Meteo')):
            if not isinstance(rows, list) or len(rows) != days or not isinstance(rows[0], dict):
                return []
            meta = dict(
                source=source, location_code=point, forecast_point_hash=point_hash(point),
                update_time=rows[0].get('update_time'), update_time_kind=rows[0].get('update_time_kind'),
            )
            if not forecast_provenance(rows, meta, source, point, at):
                return []

        def project(row):
            return {
                'min_c': measurement(row['temperature_min']), 'max_c': measurement(row['temperature_max']),
                'updated_at': row['update_time'], 'update_time_kind': row['update_time_kind'],
            }

        comparisons = []
        for q, o in zip(qweather_forecast, openmeteo_forecast):
            left, right = project(q), project(o)
            comparisons.append({
                'date': q['date'], 'data_source': 'QWeather+Open-Meteo', 'comparison_only': True,
                'model_count': 2, 'model_names': ['QWeather', 'Open-Meteo'],
                'forecast_point_hash': point_hash(point),
                'by_provider': {'QWeather': left, 'Open-Meteo': right},
                'min_gap_c': abs(left['min_c'] - right['min_c']),
                'max_gap_c': abs(left['max_c'] - right['max_c']),
            })
        return comparisons

    def get_short_term_nowcast(self, city="都昌", hours=6):
        """旧短临接口提供公共点逐小时模式预报。气温按整点，降水按以该点开始的一小时。"""
        def unavailable(reason):
            return {'available': False, 'source': 'Open-Meteo', 'reason': reason, 'timeline': []}

        if type(hours) is not int or not 1 <= hours <= 24:
            return unavailable('invalid_hours')
        location = self._get_location(city)
        point = self._parse_lon_lat(location)
        if not point:
            return unavailable('location_not_lon_lat')
        try:
            payload, started, received = _om_query(point, {
                'hourly': 'precipitation_probability,precipitation,temperature_2m,weather_code',
                'forecast_hours': hours + 1, 'precipitation_unit': 'mm',
            }, 'openmeteo_nowcast_hourly')
            return self._rain_timeline(payload, started, received, location, hours) or unavailable('invalid_hourly')
        except (requests.RequestException, ValueError, TypeError, OverflowError, RecursionError, OSError) as exc:
            logging.getLogger(__name__).warning("逐时降水预报暂缺 (%s)", type(exc).__name__)
            return unavailable('fetch_failed')

    def _rain_timeline(self, payload, started, received, point, hours):
        """按完整当地时钟核验。旧端会把缺测概率画成 0%，所以概率缺一段就不返回时间轴。"""
        clock = started.astimezone(LOCAL).replace(minute=0, second=0, microsecond=0)
        hour = timedelta(hours=1)
        ticks = [clock + i * hour for i in range(hours + 1)]
        series = payload.get('hourly')
        if (received >= ticks[1] or not _provider_payload(series, 'Open-Meteo')
                or not om_has_units(payload, 'hourly', 'precipitation_probability')
                or series.get('time') != [t.strftime('%Y-%m-%dT%H:%M') for t in ticks]):
            return None

        def values(field, unit, low, high):
            column = series.get(field)
            if (payload['hourly_units'].get(field) != unit
                    or not isinstance(column, list) or len(column) != len(ticks)):
                return [None] * len(ticks)
            return [measurement(v, low, high) if type(v) in (float, int) else None for v in column]

        pops = values('precipitation_probability', '%', 0, 100)
        amounts = values('precipitation', 'mm', 0, 1000)
        temps = values('temperature_2m', '°C', -90, 60)
        codes = values('weather_code', 'wmo code', 0, 99)
        # 文档的降水量、概率均指报文时刻前一小时。第一项覆盖已过去的时段，不能拿来提示下一小时。
        if any(value is None for value in pops[1:]):
            return None
        timeline = []
        for i, tick in enumerate(ticks[:-1]):
            start, end, pop = tick.isoformat(), ticks[i + 1].isoformat(), pops[i + 1]
            condition = self._weather_code_to_text(codes[i + 1])
            timeline.append({
                'time': start, 'end': end, 'temperature': temps[i],
                'precipitation_probability': pop, 'precipitation_mm': amounts[i + 1],
                'condition': condition if condition != '未知' else None, 'condition_time': end,
            })
        fetched = received.astimezone(LOCAL)
        return {
            'available': True, 'source': 'Open-Meteo', 'product': 'hourly_forecast',
            'location': DEFAULT_CITY_LABEL, 'weather_point_hash': point_hash(point),
            'grid_latitude': payload['latitude'], 'grid_longitude': payload['longitude'],
            'issued_at': None, 'started_at': started.astimezone(LOCAL).isoformat(),
            'fetched_at': fetched.isoformat(), 'generated_at': fetched.isoformat(),
            'expires_at': min(fetched + timedelta(minutes=30), ticks[1]).isoformat(),
            'update_time_kind': 'retrieved', 'timezone': 'Asia/Shanghai',
            'units': dict(_RAIN_UNITS), **_rain_summary(timeline),
        }

    def _get_mock_weather(self):
        """兼容旧调用，所有来源失败后仅返回空值状态。"""
        return get_fallback_weather_data()

    def get_weather_forecast(self, city="都昌", days=7):
        """保留兼容入口，只返回单一来源完整批次，避免模型间平均出不存在的一天。"""
        if type(days) is not int or not 1 <= days <= 7:
            return []
        sources = [('QWeather', self.get_qweather_daily_forecast)]
        if self.use_openmeteo_fallback:
            sources.append(('Open-Meteo', self.get_openmeteo_daily_forecast))
        for source, fetch in sources:
            result = fetch(city, days)
            if not valid_source_flags(result, source) or result.get('success') is not True:
                continue
            rows = result.get('daily')
            if (isinstance(rows, list) and len(rows) == days
                    and forecast_provenance(rows, result.get('meta'), source, self._get_location(city), utcnow())):
                return rows
        return []

    def _get_mock_forecast(self, days=7):
        """兼容旧调用，不生成随机数。"""
        return []

    def _resolve_usable_aqi(self, weather_data, *, is_forecast=False):
        """所有空气提醒经过同一入口。无时刻或者标准不明的高值也不能决定开关窗。"""
        if is_forecast or not isinstance(weather_data, dict) or not is_air_quality_available(weather_data):
            return None, False
        return measurement(weather_data.get('aqi'), 0, 500), True

    def evaluate_window_ventilation_gate(self, weather_data, *, is_forecast=False):
        """只解释当前空气参考值。100 是站内核对线，不能推导室内环境或未来的空气情况。"""
        aqi_val, aq_verified = self._resolve_usable_aqi(weather_data, is_forecast=is_forecast)
        display = str(aqi_val).removesuffix('.0')
        if aqi_val is not None and aqi_val >= 100:
            return {
                'window_action': 'close_and_purify',
                'allow_open_window': False,
                'force_close_window': True,
                'air_quality_available': aq_verified,
                'aqi': aqi_val,
                'guidance_zh': (
                    f'当前 AQI {display}，达到站内提醒线 100。先核对当地空气提示。'
                    '如室外有烟尘，室内能保持凉爽时可关闭门窗，按需净化空气和湿式清扫。'
                    '屋里过热时，先联系家人到更凉爽、空气更好的地方。'
                ),
            }
        if aq_verified and aqi_val is not None and aqi_val < 100:
            return {
                'window_action': 'open_morning_evening_night',
                'allow_open_window': True,
                'force_close_window': False,
                'air_quality_available': True,
                'aqi': aqi_val,
                'guidance_zh': (
                    f'当前 AQI {display}，低于站内提醒线 100。开窗前再查当地空气提示。'
                    '天气炎热时，等外面比室内凉、空气适合通风时再开窗。'
                ),
            }
        return {
            'window_action': 'hold_no_blind_open',
            'allow_open_window': False,
            'force_close_window': False,
            'air_quality_available': False,
            'aqi': None,
            'guidance_zh': (
                '空气实况暂缺，暂不建议盲目开窗通风。请先核对室内外温度与当地空气提示。'
            ),
        }

    def identify_extreme_weather(self, weather_data):
        """按站内规则独立提示气温、日预报、湿度、风和空气。每一项只使用已核验的量。"""
        data = weather_data if isinstance(weather_data, dict) else {}
        if not valid_source_flags(data) or data.get('temperature_unit', '°C') != '°C':
            data = {}
        now = utcnow()
        temp = observed_temperature(data, now)
        low, high = daily_extremes(data, now)
        conditions = []

        def add(kind, severity, description):
            conditions.append({'type': kind, 'severity': severity, 'description': description})

        if temp is not None and temp >= HOT_DAY_C:
            add('高温', '高', f'当前参考气温 {temp:g}°C')
        elif high is not None and high >= HOT_DAY_C:
            add('高温', '高', f'今日预报最高气温 {high:g}°C')
        if temp is not None and temp <= COLD_DAY_C:
            add('低温', '高', f'当前参考气温 {temp:g}°C')
        elif low is not None and low <= COLD_DAY_C:
            add('低温', '高', f'今日预报最低气温 {low:g}°C')
        if high is not None and low is not None and high - low > 15:
            add('温差过大', '中', f'今日预报温差 {high - low:g}°C')
        if temp is not None:
            humidity = measurement(data.get('humidity'), 0, 100)
            speed = wind_speed_ms(data)
            if humidity is not None and humidity > 85:
                add('高湿度', '中', f'当前相对湿度 {humidity:g}%')
            if speed is not None and speed > 10:
                add('强风', '中', f'当前风速 {speed:g} m/s')

        aqi, _ = self._resolve_usable_aqi(data)
        if aqi is not None and aqi >= 100:
            add('空气提醒', '高' if aqi > 200 else '中' if aqi > 150 else '低',
                f'当前 AQI {aqi:g}，达到站内空气提醒线')

        supported = temp is not None or high is not None or aqi is not None
        return {
            'status': 'ok' if supported else 'unavailable',
            'is_extreme': bool(conditions) if supported else None,
            'conditions': conditions,
        }

    def analyze_weather_disease_correlation(self, weather_conditions, disease_records):
        """兼容旧入口。此处没有经核实的配对数据或估计量，不返回固定相关系数。"""
        return {}

    def generate_weather_alert(self, location, weather_data):
        """站内提醒独立于官方预警，不用命中条数推导颜色等级。"""
        extreme_result = self.identify_extreme_weather(weather_data)
        if not extreme_result['is_extreme']:
            return None

        alert_level = '天气提醒'
        # 生成预警内容
        descriptions = [c['description'] for c in extreme_result['conditions']]
        
        ventilation_gate = self.evaluate_window_ventilation_gate(weather_data)
        alert = {
            'location': DEFAULT_CITY_LABEL, 'source': 'AppThreshold', 'is_official': False,
            'alert_level': alert_level,
            'alert_type': '、'.join([c['type'] for c in extreme_result['conditions']]),
            'description': '。'.join(descriptions),
            'ventilation_gate': ventilation_gate,
            'recommendations': self._generate_recommendations(
                extreme_result['conditions'],
                weather_data=weather_data,
            ),
        }
        
        return alert
    
    def _generate_recommendations(self, conditions, weather_data=None):
        """根据极端天气条件生成健康建议（以 AQI 门控避免高湿与重污染开闭窗矛盾）。"""
        recommendations = []
        
        condition_types = [c['type'] for c in conditions]
        gate = self.evaluate_window_ventilation_gate(weather_data)

        if '高温' in condition_types:
            recommendations.append('核对去程和返程的体感，提前找好纳凉处。')
        if '低温' in condition_types:
            recommendations.append('出发前再核对气温和风速，安排好保暖和接送。')
        if '温差过大' in condition_types:
            recommendations.append('早晚注意增减衣物。')
        if '强风' in condition_types:
            recommendations.append('看一下当地大风预警和沿途情况，再决定是否改期。')

        if '高湿度' in condition_types or '空气提醒' in condition_types or gate['force_close_window']:
            recommendations.append(gate['guidance_zh'])

        return list(dict.fromkeys(recommendations))
    
    def calculate_risk_index(self, weather_data, user_health_profile):
        """保留旧入口的字段。个人评估由专用服务处理，不按疾病条目或提醒个数累加。"""
        return {
            'status': 'unavailable', 'reason': 'personal_assessment_required',
            'risk_score': None, 'risk_level': None, 'weather': self.identify_extreme_weather(weather_data),
        }

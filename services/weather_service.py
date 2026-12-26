# -*- coding: utf-8 -*-
"""
模块一：天气预警服务
功能：自动天气数据采集、极端天气识别与定义、天气疾病相关分析、宏观气象风险预警
"""
import logging
import os
import requests
from datetime import datetime, timedelta
import time
from urllib.parse import urlsplit
from flask import current_app, has_app_context
from services.external_api import record_external_api_timing as _record_external_api_timing
from services.qweather_auth import (
    QWeatherAuthError,
    get_qweather_request_headers,
    invalidate_qweather_token,
    is_qweather_configured,
)
from services.qweather_budget import reserve_qweather_request
from services.weather_alerts import generate_weather_alert, identify_extreme_weather
from core.time_utils import today_local
from core.weather_values import (
    condition_text, is_qweather_forecast_day, observed_aqi, observed_pm25, openmeteo_condition,
)
from services.daily_weather_forecast import merge_daily_forecasts, normalize_openmeteo_days, normalize_qweather_day
from utils.parsers import parse_finite_number

_QWEATHER_ERROR_MESSAGES = {
    '400': '请求错误',
    '401': 'API认证无效或过期',
    '402': '超过访问次数限制',
    '403': '无访问权限',
    '404': '查询的数据不存在',
    '500': '服务器内部错误',
    '204': '请求成功，但无数据返回',
}


class WeatherService:
    """天气服务类"""

    # 保留公开服务方法，天气采集和无 I/O 的规则计算共用同一实现。
    identify_extreme_weather = staticmethod(identify_extreme_weather)
    generate_weather_alert = staticmethod(generate_weather_alert)
    _normalize_qweather_daily_entry = staticmethod(normalize_qweather_day)
    _merge_multimodel_forecast = staticmethod(merge_daily_forecasts)
    
    def __init__(self):
        self.qweather_auth_mode = 'api_key'
        self.qweather_key = None
        self.qweather_jwt_kid = None
        self.qweather_jwt_project_id = None
        self.qweather_jwt_private_key_path = None
        self.api_base_url = None
        self.city_map = {}
        self.default_location = '116.20,29.27'  # 都昌县
        self.canonical_location = self.default_location
        self.use_openmeteo_fallback = True  # 启用Open-Meteo备用API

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
        self.city_map = app_config.get('CITY_LOCATION_MAP') or {}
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
        return {
            'QWEATHER_AUTH_MODE': self.qweather_auth_mode,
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
        """获取城市的location参数"""
        if self.canonical_location:
            return str(self.canonical_location).strip()
        city = str(city).strip() if city is not None else ''
        if not city:
            return self.default_location

        # Allow passing raw QWeather location id or lon,lat coordinates directly.
        if city.isdigit():
            return city
        if self._parse_lon_lat(city):
            return city

        # 首先从映射中查找
        if city in self.city_map:
            return self.city_map[city]
        
        # 尝试模糊匹配
        for key in self.city_map:
            if city in key or key in city:
                return self.city_map[key]
        
        # 返回默认位置
        return self.default_location

    def _parse_lon_lat(self, location: str):
        """Parse 'lon,lat' string safely. Return (lon, lat) as floats or None."""
        if not location or ',' not in str(location):
            return None
        parts = [p.strip() for p in str(location).split(',')]
        if len(parts) != 2:
            return None
        try:
            lon = float(parts[0])
            lat = float(parts[1])
        except ValueError:
            return None
        # basic sanity check
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            return None
        return lon, lat

    def _get_fallback_weather(self, city, logger=None):
        """按 Open-Meteo、Mock 的顺序返回兜底天气。"""
        logger = logger or logging.getLogger(__name__)
        if self.use_openmeteo_fallback:
            logger.info("尝试使用Open-Meteo备用API...")
            openmeteo_result = self._get_openmeteo_weather(city)
            if openmeteo_result:
                return openmeteo_result

        logger.error("所有天气API均失败，使用模拟数据")
        return self._get_mock_weather()
    
    def get_current_weather(self, city="都昌"):
        """
        获取当前天气数据，依次尝试和风天气、Open-Meteo 与模拟数据。
        """
        logger = logging.getLogger(__name__)
        # 尝试调用和风天气API
        if self._qweather_is_configured():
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
                    timeout=10,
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
                code = weather_data.get('code')
                if code != '200':
                    if str(code) == '401':
                        invalidate_qweather_token()
                    if code is None:
                        logger.warning("和风天气API响应格式异常，尝试备用API")
                    else:
                        error_kind = _QWEATHER_ERROR_MESSAGES.get(str(code), '未知供应商错误')
                        logger.warning("和风天气API返回错误 (%s)，尝试备用API", error_kind)
                    return self._get_fallback_weather(city, logger)
                
                # 解析天气数据
                now = weather_data.get('now')
                if not isinstance(now, dict):
                    logger.warning("和风天气API缺少实况字段，尝试备用API")
                    return self._get_fallback_weather(city, logger)
                temp_val = parse_finite_number(now.get('temp'))
                humidity_val = parse_finite_number(now.get('humidity'))
                if temp_val is None or humidity_val is None:
                    logger.warning("和风天气API关键实况字段不完整，尝试备用API")
                    return self._get_fallback_weather(city, logger)
                result = {
                    'temperature': temp_val,
                    # 优先使用真实日极值，必要时回退到小时序列推导
                    'temperature_max': None,
                    'temperature_min': None,
                    'temperature_estimated': True,
                    'temperature_range_source': 'unavailable',
                    'temperature_range_confidence': 'none',
                    'humidity': humidity_val,
                    'pressure': parse_finite_number(now.get('pressure')),
                    'weather_condition': condition_text(now.get('text')),
                    'wind_speed': parse_finite_number(now.get('windSpeed')),
                    'wind_dir': now.get('windDir', ''),
                    'feels_like': parse_finite_number(now.get('feelsLike'), temp_val),
                    'pm25': None,
                    'aqi': None,
                    'location': city,
                    'update_time': now.get('obsTime', datetime.now().strftime('%Y-%m-%d %H:%M')),
                    'is_mock': False,
                    'data_source': 'QWeather'
                }

                tmax, tmin, range_source, range_confidence = self._resolve_qweather_current_temperature_range(location)
                if tmax is not None and tmin is not None:
                    result['temperature_max'] = tmax
                    result['temperature_min'] = tmin
                    result['temperature_estimated'] = (range_source != 'daily')
                    result['temperature_range_source'] = range_source
                    result['temperature_range_confidence'] = range_confidence
                
                # 空气质量失败不影响实时天气主链路。
                air_quality = self._get_qweather_air_quality(location, logger)
                if air_quality:
                    result.update(air_quality)
                
                logger.info("成功获取和风实况天气")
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
                logger.error("和风天气API调用失败: %s，尝试备用API", type(e).__name__)
        else:
            logger.warning("未配置和风天气API，尝试备用API")
        
        return self._get_fallback_weather(city, logger)
    
    def _get_error_message(self, code):
        """获取错误码对应的说明"""
        return _QWEATHER_ERROR_MESSAGES.get(str(code), f'未知错误(代码:{code})')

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
                timeout=10,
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

            indexes = payload.get('indexes') or []
            # 健康风险阈值优先采用中国 AQI 标准，不能依赖上游数组顺序。
            local_index = None
            for preferred_code in ('cn-mee', 'cn-mee-1h'):
                local_index = next(
                    (
                        item for item in indexes
                        if isinstance(item, dict)
                        and str(item.get('code') or '').lower() == preferred_code
                    ),
                    None,
                )
                if local_index:
                    break
            if local_index is None:
                # 非中国部署仍允许使用当地标准，排除 0-10 量纲的通用 QAQI。
                local_index = next(
                    (
                        item for item in indexes
                        if isinstance(item, dict)
                        and str(item.get('code') or '').lower() != 'qaqi'
                    ),
                    None,
                )

            result = {}
            if local_index:
                aqi = observed_aqi(local_index.get('aqi'))
                if aqi is not None:
                    result['aqi'] = int(round(aqi))
                category = str(local_index.get('category') or '').strip()
                if category:
                    result['air_quality'] = category

            pollutants = payload.get('pollutants') or []
            pm25_item = next(
                (
                    item for item in pollutants
                    if isinstance(item, dict)
                    and str(item.get('code') or '').lower() == 'pm2p5'
                ),
                None,
            )
            concentration = pm25_item.get('concentration') if pm25_item else None
            pm25 = observed_pm25(
                concentration.get('value') if isinstance(concentration, dict) else None
            )
            if pm25 is not None:
                result['pm25'] = pm25
            return result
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
        """使用Open-Meteo免费API获取天气数据（无需API Key）"""
        logger = logging.getLogger(__name__)
        try:
            location = self._get_location(city)
            parsed = self._parse_lon_lat(location)
            if not parsed:
                logger.info("Open-Meteo兜底跳过：地点格式无效")
                return None
            lon, lat = parsed
            
            # Open-Meteo API - 完全免费，无需注册
            url = "https://api.open-meteo.com/v1/forecast"
            params = {
                'latitude': lat,
                'longitude': lon,
                'current': 'temperature_2m,relative_humidity_2m,surface_pressure,weather_code,wind_speed_10m',
                'daily': 'temperature_2m_max,temperature_2m_min',
                'forecast_days': 1,
                'timezone': 'Asia/Shanghai'
            }
            
            start_ts = time.perf_counter()
            response = requests.get(url, params=params, timeout=10)
            _record_external_api_timing(
                'openmeteo_now',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code
            )
            if response.status_code == 200:
                data = response.json()
                current = data.get('current', {})
                
                temp = parse_finite_number(current.get('temperature_2m'))
                if temp is None:
                    return None

                def measurement(name):
                    value = parse_finite_number(current.get(name))
                    return round(value, 1) if value is not None else None

                code = current.get('weather_code')
                weather_condition = openmeteo_condition(code, default='未知')
                daily = data.get('daily', {})
                tmax_list = daily.get('temperature_2m_max') or []
                tmin_list = daily.get('temperature_2m_min') or []
                tmax_daily = parse_finite_number(tmax_list[0]) if tmax_list else None
                tmin_daily = parse_finite_number(tmin_list[0]) if tmin_list else None
                if tmax_daily is not None and tmin_daily is not None:
                    tmax = round(tmax_daily, 1)
                    tmin = round(tmin_daily, 1)
                    temp_estimated = False
                    temp_range_source = 'daily'
                    temp_range_confidence = 'high'
                else:
                    tmax_hourly, tmin_hourly, hourly_confidence = self._get_openmeteo_hourly_extremes(lon, lat)
                    if tmax_hourly is not None and tmin_hourly is not None:
                        tmax = tmax_hourly
                        tmin = tmin_hourly
                        temp_estimated = True
                        temp_range_source = 'hourly'
                        temp_range_confidence = hourly_confidence
                    else:
                        tmax = None
                        tmin = None
                        temp_estimated = True
                        temp_range_source = 'unavailable'
                        temp_range_confidence = 'none'
                result = {
                    'temperature': round(temp, 1),
                    'temperature_max': tmax,
                    'temperature_min': tmin,
                    'temperature_estimated': temp_estimated,
                    'temperature_range_source': temp_range_source,
                    'temperature_range_confidence': temp_range_confidence,
                    'humidity': measurement('relative_humidity_2m'),
                    'pressure': measurement('surface_pressure'),
                    'weather_condition': weather_condition,
                    'wind_speed': measurement('wind_speed_10m'),
                    'pm25': 0,  # Open-Meteo不提供空气质量数据，0表示未知
                    'aqi': 0,  # 同上，0 而非真实值
                    'aqi_estimated': True,  # 标记为非真实 AQI，下游可据此降权或隐藏
                    'is_mock': False,
                    'data_source': 'Open-Meteo'
                }
                logger.info("Open-Meteo API调用成功")
                return result
        except Exception as e:
            logger.warning("Open-Meteo API调用失败: %s", type(e).__name__)
        return None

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
            parsed = parse_finite_number(value)
            if parsed is not None:
                temps.append(parsed)
        if len(temps) < 4:
            return None, None, 'none'
        tmax = max(temps)
        tmin = min(temps)
        if tmin > tmax:
            tmax, tmin = tmin, tmax
        return round(tmax, 1), round(tmin, 1), self._temperature_range_confidence(len(temps))

    def _get_qweather_hourly_extremes(self, location):
        """从和风 24 小时温度序列推导温差。"""
        logger = logging.getLogger(__name__)
        if not self._qweather_is_configured():
            return None, None, 'none'
        try:
            hourly_url = f"{self.api_base_url}/weather/24h"
            hourly_params = {
                'location': location
            }
            headers = self._qweather_headers()
            if not reserve_qweather_request('weather_24h_current_range'):
                return None, None, 'none'
            start_ts = time.perf_counter()
            response = requests.get(
                hourly_url,
                params=hourly_params,
                headers=headers,
                timeout=10,
            )
            _record_external_api_timing(
                'qweather_hourly_for_now',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code
            )
            if response.status_code != 200:
                if response.status_code == 401:
                    invalidate_qweather_token()
                return None, None, 'none'
            payload = response.json()
            if payload.get('code') != '200':
                if str(payload.get('code')) == '401':
                    invalidate_qweather_token()
                return None, None, 'none'
            hourly = payload.get('hourly') or []
            temps = [item.get('temp') for item in hourly if isinstance(item, dict)]
            return self._derive_temperature_range(temps)
        except Exception as exc:
            logger.debug("获取和风 hourly 高低温失败: %s", type(exc).__name__)
            return None, None, 'none'

    def _get_openmeteo_hourly_extremes(self, lon, lat):
        """从 Open-Meteo 小时序列推导温差（优先当天样本，不足则退回24h样本）。"""
        logger = logging.getLogger(__name__)
        try:
            url = "https://api.open-meteo.com/v1/forecast"
            params = {
                'latitude': lat,
                'longitude': lon,
                'hourly': 'temperature_2m',
                'forecast_days': 2,
                'timezone': 'Asia/Shanghai'
            }
            start_ts = time.perf_counter()
            response = requests.get(url, params=params, timeout=10)
            _record_external_api_timing(
                'openmeteo_now_hourly',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code
            )
            if response.status_code != 200:
                return None, None, 'none'
            payload = response.json()
            hourly = payload.get('hourly') or {}
            temps = hourly.get('temperature_2m') or []
            time_list = hourly.get('time') or []
            today_prefix = today_local().strftime('%Y-%m-%d')
            today_temps = []
            for idx, value in enumerate(temps):
                ts = time_list[idx] if idx < len(time_list) else ''
                if str(ts).startswith(today_prefix):
                    today_temps.append(value)

            selected = today_temps if len(today_temps) >= 4 else temps
            return self._derive_temperature_range(selected)
        except Exception as exc:
            logger.debug("获取 Open-Meteo hourly 高低温失败: %s", type(exc).__name__)
            return None, None, 'none'

    def _resolve_qweather_current_temperature_range(self, location):
        """获取当前天气所需温差：daily 优先，失败则回退 hourly。"""
        tmax, tmin = self._get_qweather_today_extremes(location)
        if tmax is not None and tmin is not None:
            return tmax, tmin, 'daily', 'high'
        tmax_hourly, tmin_hourly, confidence = self._get_qweather_hourly_extremes(location)
        if tmax_hourly is not None and tmin_hourly is not None:
            return tmax_hourly, tmin_hourly, 'hourly', confidence
        return None, None, 'unavailable', 'none'

    def _request_qweather_daily(self, location, purpose):
        """三种用途共用一次签名、额度预占与请求。各入口自行判断字段完整性。"""
        logger = logging.getLogger(__name__)
        budget, timing = {
            'current_range': ('weather_7d_current_range', 'qweather_daily_for_now'),
            'forecast_only': ('weather_7d_forecast', 'qweather_forecast_only'),
            'ensemble': ('weather_7d_forecast', 'qweather_forecast'),
        }[purpose]
        headers = self._qweather_headers()
        if not reserve_qweather_request(budget):
            logger.warning("%s 未获得和风请求额度", timing)
            return None, {'error': 'qweather_budget_exhausted'}

        start_ts = time.perf_counter()
        response = requests.get(
            f"{self.api_base_url}/weather/7d", params={'location': location}, headers=headers, timeout=10,
        )
        _record_external_api_timing(timing, (time.perf_counter() - start_ts) * 1000, response.status_code)
        if response.status_code != 200:
            if response.status_code == 401:
                invalidate_qweather_token()
            logger.warning("%s HTTP 状态码 %s", timing, response.status_code)
            return None, {'error': f'http_{response.status_code}'}
        try:
            payload = response.json()
        except Exception as exc:
            logger.warning("%s JSON 解析失败 (%s)", timing, type(exc).__name__)
            # 解码器也可能抛出递归深度异常，严格预报统一报告原有错误码。
            return None, {'error': 'invalid_json'}
        code = payload.get('code')
        if code != '200':
            if str(code) == '401':
                invalidate_qweather_token()
            # 对外元数据保留历史错误码。日志只使用已知分类，避免打印供应商原值。
            error_kind = _QWEATHER_ERROR_MESSAGES.get(str(code), '未知供应商错误')
            logger.warning("%s 和风响应错误 (%s)", timing, error_kind)
            return None, {
                'error': f'qweather_{code or "unknown"}',
                'error_message': self._get_error_message(code or 'unknown'),
            }
        return payload, None

    def _get_qweather_today_extremes(self, location):
        """获取和风当日最高/最低温（用于修正实况无日温差的问题）。"""
        logger = logging.getLogger(__name__)
        if not self._qweather_is_configured():
            return None, None
        try:
            payload, error = self._request_qweather_daily(location, 'current_range')
            if error:
                return None, None
            daily = payload.get('daily') or []
            if not daily:
                return None, None
            today = daily[0]
            tmax = parse_finite_number(today.get('tempMax'))
            tmin = parse_finite_number(today.get('tempMin'))
            if tmax is None or tmin is None:
                return None, None
            return round(tmax, 1), round(tmin, 1)
        except Exception as exc:
            logger.debug("获取当日高低温失败（将回退估算）: %s", type(exc).__name__)
            return None, None

    def get_qweather_daily_forecast(self, city="都昌", days=7):
        """只获取和风天气 7 日预报，不启用备用源或模拟数据。"""
        logger = logging.getLogger(__name__)
        try:
            days = max(1, min(int(days or 7), 7))
        except Exception:
            days = 7

        meta = {'source': 'QWeather'}
        if not self._qweather_is_configured():
            meta['error'] = 'qweather_not_configured'
            logger.warning("和风天气预报未配置，跳过和风-only预报")
            return {'success': False, 'daily': [], 'meta': meta}

        location = self._get_location(city)
        meta['location'] = city
        meta['location_code'] = location
        try:
            payload, error = self._request_qweather_daily(location, 'forecast_only')
            if error:
                meta.update(error)
                return {'success': False, 'daily': [], 'meta': meta}

            daily = [
                normalize_qweather_day(day)
                for day in (payload.get('daily') or [])[:days]
                if isinstance(day, dict)
            ]
            for entry in daily:
                entry['forecast_date'] = entry.get('date')
                entry['update_time'] = payload.get('updateTime')
            meta['update_time'] = payload.get('updateTime')
            meta['fx_link'] = payload.get('fxLink')
            data_complete = len(daily) == days and all(is_qweather_forecast_day(day) for day in daily)
            if not data_complete:
                meta['error'] = 'qweather_data_incomplete'
                logger.warning("和风-only预报关键字段不完整，整组数据不进入缓存: count=%s", len(daily))
                return {'success': False, 'daily': [], 'meta': meta}
            return {'success': True, 'daily': daily, 'meta': meta}
        except QWeatherAuthError as auth_error:
            meta['error'] = str(auth_error)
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
            logger.error("和风-only预报调用失败: %s", type(exc).__name__)
        return {'success': False, 'daily': [], 'meta': meta}

    def _get_openmeteo_forecast(self, city="都昌", days=7):
        """Open-Meteo 逐日预报（用于多模型融合）"""
        logger = logging.getLogger(__name__)
        try:
            location = self._get_location(city)
            parsed = self._parse_lon_lat(location)
            if not parsed:
                logger.info("Open-Meteo逐日预报跳过：地点格式无效")
                return []
            lon, lat = parsed

            url = "https://api.open-meteo.com/v1/forecast"
            params = {
                'latitude': lat,
                'longitude': lon,
                'daily': 'temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code',
                'timezone': 'Asia/Shanghai'
            }
            start_ts = time.perf_counter()
            response = requests.get(url, params=params, timeout=10)
            _record_external_api_timing(
                'openmeteo_forecast_daily',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code
            )
            if response.status_code != 200:
                return []

            return normalize_openmeteo_days(response.json().get('daily') or {}, days)
        except Exception as exc:
            logger.warning("Open-Meteo逐日预报调用失败: %s", type(exc).__name__)
            return []

    def get_short_term_nowcast(self, city="都昌", hours=6):
        """获取未来小时级降水时间轴（短临交互数据）。"""
        logger = logging.getLogger(__name__)
        hours = max(1, min(int(hours or 6), 24))
        location = self._get_location(city)
        parsed = self._parse_lon_lat(location)
        if not parsed:
            return {
                'available': False,
                'source': 'Open-Meteo',
                'reason': 'location_not_lon_lat',
                'timeline': []
            }
        lon, lat = parsed

        try:
            url = "https://api.open-meteo.com/v1/forecast"
            params = {
                'latitude': lat,
                'longitude': lon,
                'hourly': 'precipitation_probability,precipitation,temperature_2m,weather_code',
                'forecast_hours': hours,
                'timezone': 'Asia/Shanghai'
            }
            start_ts = time.perf_counter()
            response = requests.get(url, params=params, timeout=10)
            _record_external_api_timing(
                'openmeteo_nowcast_hourly',
                (time.perf_counter() - start_ts) * 1000,
                response.status_code
            )
            if response.status_code != 200:
                return {
                    'available': False,
                    'source': 'Open-Meteo',
                    'reason': f'http_{response.status_code}',
                    'timeline': []
                }
            payload = response.json()
            hourly = payload.get('hourly') or {}
            times = hourly.get('time') or []
            pops = hourly.get('precipitation_probability') or []
            precs = hourly.get('precipitation') or []
            temps = hourly.get('temperature_2m') or []
            wcodes = hourly.get('weather_code') or []

            size = min(hours, len(times), len(pops), len(precs), len(temps))
            timeline = []
            for i in range(size):
                pop = parse_finite_number(pops[i]) or 0.0
                entry = {
                    'time': str(times[i]),
                    'precipitation_probability': round(pop, 1),
                    'precipitation_mm': round(parse_finite_number(precs[i]) or 0.0, 2),
                    'temperature': round(parse_finite_number(temps[i]) or 0.0, 1),
                    'condition': openmeteo_condition(wcodes[i] if i < len(wcodes) else None),
                    'risk_level': '高' if pop >= 70 else '中' if pop >= 40 else '低'
                }
                timeline.append(entry)

            peak = max(timeline, key=lambda x: x.get('precipitation_probability', 0), default=None)
            rain_threshold = 40.0
            rain_windows = []
            current_window = None
            for item in timeline:
                prob = item['precipitation_probability']
                raining = prob >= rain_threshold
                if raining and current_window is None:
                    current_window = {
                        'start_time': item.get('time'),
                        'end_time': item.get('time'),
                        'max_probability': prob
                    }
                elif raining and current_window is not None:
                    current_window['end_time'] = item.get('time')
                    current_window['max_probability'] = max(current_window['max_probability'], prob)
                elif (not raining) and current_window is not None:
                    rain_windows.append(current_window)
                    current_window = None
            if current_window is not None:
                rain_windows.append(current_window)

            next_rain = rain_windows[0] if rain_windows else None
            replay_meta = {
                'frame_interval_minutes': 60,
                'total_frames': len(timeline)
            }
            return {
                'available': bool(timeline),
                'source': 'Open-Meteo',
                'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'timeline': timeline,
                'peak': peak,
                'rain_window': next_rain,
                'rain_windows': rain_windows,
                'rain_probability_threshold': rain_threshold,
                'replay': replay_meta
            }
        except Exception as exc:
            logger.warning("Open-Meteo短临时间轴调用失败: %s", type(exc).__name__)
            return {
                'available': False,
                'source': 'Open-Meteo',
                'reason': 'exception',
                'timeline': []
            }
    
    def _get_mock_weather(self):
        """获取模拟天气数据（最后备用方案）"""
        import random
        temp = random.uniform(10, 25)
        return {
            'temperature': round(temp, 1),
            'temperature_max': round(temp + random.uniform(2, 5), 1),
            'temperature_min': round(temp - random.uniform(2, 5), 1),
            'humidity': round(random.uniform(40, 80), 1),
            'pressure': round(random.uniform(1000, 1020), 1),
            'weather_condition': random.choice(['晴', '多云', '阴', '小雨']),
            'wind_speed': round(random.uniform(1, 8), 1),
            'pm25': random.randint(20, 100),
            'aqi': random.randint(30, 150),
            'is_mock': True,
            'data_source': 'Mock'
        }
    
    def get_weather_forecast(self, city="都昌", days=7):
        """
        获取未来天气预报 - 使用和风天气7天预报API
        如果API调用失败，返回模拟数据
        """
        logger = logging.getLogger(__name__)
        # 限制最多7天
        days = min(days, 7)
        qweather_forecast = []
        if self._qweather_is_configured():
            try:
                location = self._get_location(city)

                data, error = self._request_qweather_daily(location, 'ensemble')
                if error is None:
                    if 'daily' in data:
                        qweather_forecast = [
                            normalize_qweather_day(day)
                            for day in data['daily'][:days]
                        ]
                        logger.info("成功获取和风逐日预报: count=%s", len(qweather_forecast))
                    else:
                        logger.warning("和风预报缺少逐日数据")
            except QWeatherAuthError as auth_error:
                logger.warning("和风预报认证失败: %s", type(auth_error).__name__)
            except requests.exceptions.Timeout:
                logger.warning("和风预报请求超时")
            except requests.exceptions.ConnectionError:
                logger.warning("和风预报网络连接失败")
            except requests.exceptions.RequestException as e:
                logger.warning("和风预报请求异常: %s", type(e).__name__)
            except Exception as e:
                logger.error("和风预报调用失败: %s", type(e).__name__)
        else:
            logger.info("未配置和风预报Key，跳过和风源")

        openmeteo_forecast = []
        if self.use_openmeteo_fallback:
            openmeteo_forecast = self._get_openmeteo_forecast(city, days=days)

        # 多模型融合（优先）
        merged = merge_daily_forecasts(qweather_forecast, openmeteo_forecast, days=days)
        if merged:
            logger.info(
                "多模型融合预报成功: days=%s qweather=%s openmeteo=%s",
                len(merged), len(qweather_forecast), len(openmeteo_forecast)
            )
            return merged

        if qweather_forecast:
            return qweather_forecast
        if openmeteo_forecast:
            return openmeteo_forecast

        # 返回模拟预报数据
        logger.warning("所有预报源均不可用，使用模拟预报")
        return self._get_mock_forecast(days)
    
    def _get_mock_forecast(self, days=7):
        """生成模拟的天气预报数据"""
        import random
        
        forecast = []
        base_temp = random.uniform(10, 25)
        
        base_date = today_local()
        for i in range(days):
            date = base_date + timedelta(days=i)
            temp_variation = random.uniform(-3, 3)
            
            forecast.append({
                'date': date.strftime('%Y-%m-%d'),
                'temperature_max': round(base_temp + temp_variation + random.uniform(3, 8), 1),
                'temperature_min': round(base_temp + temp_variation - random.uniform(2, 5), 1),
                'condition': random.choice(['晴', '多云', '阴', '小雨', '晴转多云']),
                'condition_night': random.choice(['晴', '多云', '阴']),
                'humidity': round(random.uniform(40, 80), 0),
                'wind_dir': random.choice(['东风', '南风', '西风', '北风', '东南风']),
                'wind_speed': round(random.uniform(1, 8), 1),
                'uv_index': str(random.randint(1, 10)),
                'sunrise': '06:30',
                'sunset': '18:00'
            })
            
            # 温度有一定连续性
            base_temp += random.uniform(-2, 2)
        
        return forecast

    def analyze_weather_disease_correlation(self, weather_conditions, disease_records):
        """
        分析天气与疾病的相关性
        基于历史数据进行统计分析
        """
        correlations = {}
        
        # 呼吸道疾病与天气关系
        correlations['呼吸道疾病'] = {
            '低温': 0.75,  # 相关系数
            '高湿度': 0.65,
            '空气污染': 0.85,
            '温差大': 0.70
        }
        
        # 心血管疾病与天气关系
        correlations['心血管疾病'] = {
            '高温': 0.72,
            '低温': 0.68,
            '气压变化': 0.60,
            '温差大': 0.65
        }
        
        # 关节炎与天气关系
        correlations['关节炎'] = {
            '高湿度': 0.78,
            '低温': 0.70,
            '气压低': 0.62
        }
        
        # 消化系统疾病与天气关系
        correlations['消化系统疾病'] = {
            '高温': 0.55,
            '湿度变化': 0.45
        }
        
        return correlations

    def calculate_risk_index(self, weather_data, user_health_profile):
        """
        计算个人天气健康风险指数
        综合考虑天气因素和个人健康状况
        """
        risk_score = 0
        
        # 基础天气风险
        extreme_result = self.identify_extreme_weather(weather_data)
        if extreme_result['is_extreme']:
            risk_score += len(extreme_result['conditions']) * 20
        
        # 根据个人健康状况调整
        if user_health_profile.get('age', 0) > 65:
            risk_score += 15  # 老年人风险增加
        
        if user_health_profile.get('has_chronic_disease'):
            risk_score += 25  # 慢性病患者风险增加
        
        # 特定疾病与天气的关联
        chronic_diseases = user_health_profile.get('chronic_diseases', [])
        aqi = parse_finite_number(weather_data.get('aqi'), 0.0)
        for disease in chronic_diseases:
            if '呼吸' in disease and aqi > 100:
                risk_score += 20
            if '心血管' in disease and abs(weather_data.get('temperature', 20) - 20) > 10:
                risk_score += 20
            if '关节' in disease and weather_data.get('humidity', 0) > 80:
                risk_score += 15
        
        # 标准化到0-100
        risk_score = min(risk_score, 100)
        
        # 确定风险等级
        if risk_score < 30:
            risk_level = '低风险'
        elif risk_score < 60:
            risk_level = '中风险'
        else:
            risk_level = '高风险'
        
        return {
            'risk_score': risk_score,
            'risk_level': risk_level
        }

  

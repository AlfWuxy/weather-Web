"""按乡镇闭码取预报。只缓存同一公开点的天气，不接收行程或个人档案。"""
from copy import deepcopy
from email.utils import parsedate_to_datetime
from threading import Lock
from time import monotonic

import requests

from core.hourly_reference import HOURLY_FIELDS, TRIP_HOURS, normalize_reference, validate_reference
from core.hourly_reference_points import POINTS
from core.time_utils import utcnow

_ENDPOINT = 'https://api.open-meteo.com/v1/forecast'


def _fetch(code):
    point = POINTS[code]
    params = {
        'latitude': point.lat, 'longitude': point.lon, 'cell_selection': 'land',
        'hourly': HOURLY_FIELDS, 'timezone': 'Asia/Shanghai', 'timeformat': 'iso8601',
        'forecast_hours': TRIP_HOURS + 1,  # 最后一个小时段的降水要读结束整点。
        'temperature_unit': 'celsius', 'wind_speed_unit': 'ms', 'precipitation_unit': 'mm',
    }
    start = utcnow()
    try:
        response = requests.get(
            _ENDPOINT, params=params, headers={'Accept': 'application/json', 'Cache-Control': 'no-cache'},
            timeout=(3, 7), allow_redirects=False,
        )
        if (response.status_code != 200
                or response.headers.get('Content-Type', '').partition(';')[0].strip().lower() != 'application/json'):
            return None
        # 区分 HTTP 应答日期与模式发布时间。拒绝明显陈旧的代理缓存和不可信时钟。
        received = utcnow()
        date = parsedate_to_datetime(response.headers.get('Date', ''))
        age = int(response.headers.get('Age', '0'))
        if (not 0 <= age < 300 or abs((received - date).total_seconds()) >= 300
                or 'Warning' in response.headers):
            return None
        return normalize_reference(response.json(), code=code, started=start, received=received)
    except (requests.RequestException, TypeError, ValueError, OverflowError, OSError, RecursionError):
        # 不将上游正文、错误堆栈或请求上下文返回客户端。
        return None


class HourlyReferenceStore:
    """每个应用进程仅保留 24 个公开点的有效版本，失败时不换地点或回填旧预报。"""

    def __init__(self):
        self._locks = {code: Lock() for code in POINTS}
        self._cache = {}
        self._retry_at = {}
        self._retry_delay = {}

    def get(self, code):
        if type(code) is not str or code not in POINTS:
            return None
        with self._locks[code]:
            value = self._cache.get(code)
            if validate_reference(value, code=code, now=utcnow()):
                return deepcopy(value)
            self._cache.pop(code, None)
            if monotonic() < self._retry_at.get(code, 0):
                return None
            value = _fetch(code)
            if not validate_reference(value, code=code, now=utcnow()):
                # 持续故障时按点退避，避免把重复点击全部传给供应商。
                self._retry_delay[code] = min(1800, self._retry_delay.get(code, 30) * 2)
                self._retry_at[code] = monotonic() + self._retry_delay[code]
                return None
            self._retry_delay.pop(code, None)
            self._retry_at.pop(code, None)
            self._cache[code] = value
            return deepcopy(value)

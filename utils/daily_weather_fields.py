# -*- coding: utf-8 -*-
"""逐日天气的原始数值和来源核对。缓存与首次请求使用同一数值口径。"""

import math
import re


def decimal_number(value):
    """接受有限数字或普通十进制字符串，先拒绝布尔、下划线等隐式转换。"""
    if type(value) not in (float, int, str):
        return None
    if isinstance(value, str) and not re.fullmatch(r"[-+]?[0-9]+(?:\.[0-9]+)?", value.strip()):
        return None
    try:
        v = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def consistent_source(row, provider):
    """请求地址确定服务商，显式冲突的状态或来源不可在结构转换中抹除。"""
    return (isinstance(row, dict)
            and row.get("source", provider) == provider
            and row.get("data_source", provider) == provider
            and row.get("success", True) is True
            and all(row.get(k, False) is False for k in (
                "is_mock", "is_demo", "stale", "is_stale", "temperature_estimated"))
            and row.get("temperature_unit", "°C") in ("°C", "C", "celsius")
            and row.get("unit", "m") in ("m", "metric")
            and not row.get("error"))


def has_cache_receipt(row, *, allow_batch=False):
    """缓存时间只能由缓存层写在批次元数据内，来源适配器和单行不能自带。"""
    return (any(k in row for k in ("receipt", "fetched_at_utc", "valid_until_utc", "issued_at_utc"))
            or (not allow_batch and any(k in row for k in ("cache_fetched_at_utc", "cache_valid_until_utc"))))


def consistent_qweather_entry(row, location, issued):
    """和风使用 fxDate 和整批 updateTime，出现重复表述时先查是否矛盾。"""
    # 供应商只发 tempMin / tempMax，标准化后的字段不应预先出现在原始回包。
    return (consistent_source(row, "QWeather") and not has_cache_receipt(row)
            and not any(k in row for k in ("temperature_min", "temperature_max", "temperature_mean"))
            and "expires_at" not in row and row.get("location_code", location) == location
            and all(row.get(k, issued) == issued for k in ("update_time", "updateTime"))
            and all(row.get(k, row.get("fxDate")) == row.get("fxDate") for k in ("date", "forecast_date")))


def valid_qweather_numbers(item):
    fields = ("temperature_min", "temperature_mean", "temperature_max", "humidity")
    low, mean, high, humidity = (decimal_number(item.get(k)) for k in fields)
    # 日均温保留两位小数，边界允许同量级的舍入差。
    return (None not in (low, mean, high, humidity)
            and -65 <= low <= high <= 65 and low - 0.005 <= mean <= high + 0.005
            and 0 <= humidity <= 100
            and ("tempMax" not in item or decimal_number(item["tempMax"]) == high)
            and ("tempMin" not in item or decimal_number(item["tempMin"]) == low))

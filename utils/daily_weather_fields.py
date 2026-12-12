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
            and not any(row.get(k) for k in ("is_mock", "is_demo", "stale", "error")))


def valid_qweather_numbers(item):
    fields = ("temperature_min", "temperature_mean", "temperature_max", "humidity")
    low, mean, high, humidity = (decimal_number(item.get(k)) for k in fields)
    # 日均温保留两位小数，边界允许同量级的舍入差。
    return (None not in (low, mean, high, humidity)
            and -65 <= low <= high <= 65 and low - 0.005 <= mean <= high + 0.005
            and 0 <= humidity <= 100)

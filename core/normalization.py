# -*- coding: utf-8 -*-
"""五层正交多指标归一化与空间/微环境纯计算底座。

只依赖标准库和项目内的纯计算模块，设计原则如下：
1. 固定上下界归一化，样本增减不改变同一组输入的刻度；
2. 物理暴露层仅使用 QWeather 实况/预报可得变量，绝不伪造 WBGT 或未来空气质量；
3. 最大值、均值和昼夜项的组合是待验证设计，按分层规则检查重复计权；
4. 全程 fail-closed，缺测/越界/未评估输入显式标定状态而不填默认魔数；
5. 全部输出保持描述性，标定为探索性行动优先级评分，不含任何禁用词或因果疗效宣称。
"""
from __future__ import annotations

import math
from typing import Any, Callable, Mapping, Sequence

from core import spatial_comparison as spatial
from core.constants import (
    INDOOR_COOLING_CODES,
    INDOOR_HEATING_CODES,
    MEDICATION_CLASS_CODES,
    MED_CLIMATE_REVIEW_CODES,
    MED_STORAGE_ENV_CODES,
    MED_SUPPLY_BUFFER_CODES,
)

# 兼容旧版的候选刻度。名称中的分位数不表示已独立核实。七日研究对照在 services/heat_history.py 单列。
DUCHANG_T95_MEAN_C = 30.2
DUCHANG_EHF_P85 = 4.75
DUCHANG_HEAT_APT_P50_C = 29.5
DUCHANG_HEAT_APT_P99_C = 44.0
DUCHANG_COLD_TMIN_P01_C = -6.5
DUCHANG_COLD_TMIN_P50_C = 5.0
DUCHANG_HOT_NIGHT_P75_C = 24.0
DUCHANG_HOT_NIGHT_P99_C = 29.0
DUCHANG_TV_P50_C = 4.9
DUCHANG_TV_P99_C = 8.3
DUCHANG_AIR_AQI_LOW = 50.0
DUCHANG_AIR_AQI_HIGH = 200.0
DUCHANG_AIR_PM25_LOW = 15.0
DUCHANG_AIR_PM25_HIGH = 150.0
STIEB_PM25_BETA = 0.000487

EXTERNAL_GOALPOSTS: dict[str, dict[str, Any]] = {
    'heat_apt_c': {'low': DUCHANG_HEAT_APT_P50_C, 'high': DUCHANG_HEAT_APT_P99_C, 'invert': False},
    'cold_tmin_c': {'low': DUCHANG_COLD_TMIN_P01_C, 'high': DUCHANG_COLD_TMIN_P50_C, 'invert': True},
    'hot_night_tmin_c': {'low': DUCHANG_HOT_NIGHT_P75_C, 'high': DUCHANG_HOT_NIGHT_P99_C, 'invert': False},
    'variability_tv_0_1_c': {'low': DUCHANG_TV_P50_C, 'high': DUCHANG_TV_P99_C, 'invert': False},
    'air_aqi': {'low': DUCHANG_AIR_AQI_LOW, 'high': DUCHANG_AIR_AQI_HIGH, 'invert': False},
    'air_pm25': {'low': DUCHANG_AIR_PM25_LOW, 'high': DUCHANG_AIR_PM25_HIGH, 'invert': False},
    'ehf_severity': {'low': 0.0, 'high': DUCHANG_EHF_P85, 'invert': False},
    'diurnal_dose': {'low': 0.45, 'high': 1.85, 'invert': False},
    # 两张历史图的刻度统一维护在 core.spatial_comparison，不向旧代理提供第二组边界。
}

_PHYSICAL_BOUNDS = {
    'temp_c': (-90.0, 60.0),
    'rh_pct': (0.0, 100.0),
    'wind_ms': (0.0, 150.0),
    'aqi': (0.0, 500.0),
    'pm25': (0.0, 1000.0),
}

_CAP_SEVERITY_FLOOR_0_4 = {
    'extreme': 4,
    '红': 4,
    '红色': 4,
    '红色预警': 4,
    'severe': 3,
    '橙': 3,
    '橙色': 3,
    '橙色预警': 3,
    'moderate': 2,
    '黄': 2,
    '黄色': 2,
    '黄色预警': 2,
    'minor': 1,
    '蓝': 1,
    '蓝色': 1,
    '蓝色预警': 1,
    'unknown': 0,
}

# 热季与冷季闭合药物边际生理敏度（正交于基础慢病标签，禁止与器官慢病重复计权）
_WARM_MED_MARGINAL_WEIGHTS = {
    'MED_ANTICHOLINERGIC': 0.35,
    'MED_PSYCHOTROPIC': 0.25,
    'MED_DIURETIC': 0.25,
    'MED_SGLT2I': 0.25,
    'MED_INSULIN': 0.20,
    'MED_SULFONYLUREA': 0.18,
    'MED_RAAS': 0.15,
    'MED_BB': 0.15,
    'MED_CCB': 0.12,
    'MED_ANTITHROMBOTIC': 0.12,
    'MED_NSAID': 0.12,
    'MED_METFORMIN': 0.12,
    'MED_NITRO_THYROID': 0.10,
    'MED_INHALER': 0.08,
}

_COLD_MED_MARGINAL_WEIGHTS = {
    'MED_INHALER': 0.30,
    'MED_ANTITHROMBOTIC': 0.12,
    'MED_INSULIN': 0.12,
    'MED_SULFONYLUREA': 0.10,
    'MED_NITRO_THYROID': 0.12,
    'MED_PSYCHOTROPIC': 0.10,
}

_COLD_BP_MED_CODES = frozenset({'MED_DIURETIC', 'MED_RAAS', 'MED_BB', 'MED_CCB'})
_MED_SAFETY_FOOTER = '请勿自行停药或更改剂量，如需调整请联系社区医师或药师复核。'


def _finite_float(value: Any, *, bounds: tuple[float, float] | None = None) -> float | None:
    """安全解析有限浮点数并可选校验物理边界；无效或布尔值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed):
        return None
    if bounds is not None and not (bounds[0] <= parsed <= bounds[1]):
        return None
    return parsed


def _clip(value: float, lower: float = 0.0, upper: float = 1.0) -> float:
    return max(lower, min(upper, float(value)))


def _convex_envelope_2(a: float, b: float) -> float:
    """二元凸包络合成：0.60*max + 0.40*mean，抑制单一突出风险被均值稀释。"""
    hi = max(a, b)
    avg = 0.5 * (a + b)
    return _clip(0.60 * hi + 0.40 * avg, 0.0, 1.0)


def external_goalpost_normalize(
    value: Any,
    low: float,
    high: float,
    invert: bool = False,
    clip: bool = True,
) -> float | None:
    """使用外部固定目标柱将指标映射到 [0, 1]，阻断样本内极值漂移。"""
    low_f = _finite_float(low)
    high_f = _finite_float(high)
    if low_f is None or high_f is None or high_f <= low_f:
        raise ValueError('外部目标柱上界 high 必须严格大于下界 low 且为有限数')

    val_f = _finite_float(value)
    if val_f is None:
        return None

    scaled = (high_f - val_f) / (high_f - low_f) if invert else (val_f - low_f) / (high_f - low_f)
    if clip:
        return _clip(scaled, 0.0, 1.0)
    return float(scaled)


def apparent_temperature_c(temp_c: Any, rh_pct: Any, wind_ms: Any) -> float | None:
    """Steadman 无辐射体感温度（仅依赖气温、相对湿度与风速）。

    公式：AT = T + 0.33*e - 0.70*W - 4.00，
    其中水汽压 e = (RH / 100) * 6.105 * exp(17.27 * T / (237.7 + T))。
    """
    t = _finite_float(temp_c, bounds=_PHYSICAL_BOUNDS['temp_c'])
    rh = _finite_float(rh_pct, bounds=_PHYSICAL_BOUNDS['rh_pct'])
    w = _finite_float(wind_ms, bounds=_PHYSICAL_BOUNDS['wind_ms'])
    if t is None or rh is None or w is None:
        return None
    vapor_pressure_hpa = (rh / 100.0) * 6.105 * math.exp((17.27 * t) / (237.7 + t))
    return float(t + 0.33 * vapor_pressure_hpa - 0.70 * w - 4.00)


def rothfusz_heat_index_c(temp_c: Any, rh_pct: Any) -> dict[str, Any]:
    """按 WPC 的华氏公式先作简式筛查，达到 80°F 再作回归与湿度修正。

    热指数适于阴凉、轻风场景。非热环境仍可复核简式，但不当作高温回归。
    https://www.wpc.ncep.noaa.gov/html/heatindex_equation.shtml
    """
    t = _finite_float(temp_c, bounds=_PHYSICAL_BOUNDS['temp_c'])
    rh = _finite_float(rh_pct, bounds=_PHYSICAL_BOUNDS['rh_pct'])
    if t is None or rh is None:
        return {'heat_index_c': None, 'domain_valid': False, 'reason': 'invalid_input'}

    tf = t * 9.0 / 5.0 + 32.0
    simple = 0.5 * (tf + 61.0 + (tf - 68.0) * 1.2 + rh * 0.094)
    screen = 0.5 * (simple + tf)
    if screen < 80.0:
        return {
            'heat_index_c': None, 'domain_valid': False, 'reason': 'below_wpc_screen',
            'screen_c': round((screen - 32.0) / 1.8, 2), 'method': 'wpc_simple',
        }

    hi_f = (
        -42.379
        + 2.04901523 * tf
        + 10.14333127 * rh
        - 0.22475541 * tf * rh
        - 0.00683783 * tf * tf
        - 0.05481717 * rh * rh
        + 0.00122874 * tf * tf * rh
        + 0.00085282 * tf * rh * rh
        - 0.00000199 * tf * tf * rh * rh
    )
    adjustment = None
    if rh < 13.0 and 80.0 <= tf <= 112.0:
        hi_f -= ((13.0 - rh) / 4.0) * math.sqrt((17.0 - abs(tf - 95.0)) / 17.0)
        adjustment = 'low_humidity'
    elif rh > 85.0 and 80.0 <= tf <= 87.0:
        hi_f += ((rh - 85.0) / 10.0) * ((87.0 - tf) / 5.0)
        adjustment = 'high_humidity'

    # 站内保守显示范围，避免极端组合的多项式外推。此处仍保留干球高温提示。
    if tf > 112.0 or hi_f > 140.0:
        return {'heat_index_c': None, 'domain_valid': False, 'reason': 'outside_display_range'}
    return {
        'heat_index_c': round((hi_f - 32.0) / 1.8, 2), 'domain_valid': True,
        'method': 'wpc_rothfusz', 'adjustment': adjustment, 'reason': 'ok',
    }


def wind_chill_c(temp_c: Any, wind_ms: Any) -> float | None:
    """NWS 体感冷温只配对同一时刻的气温和风速，不能推断道路结冰。

    https://www.weather.gov/safety/cold-wind-chill-chart
    """
    t = _finite_float(temp_c, bounds=_PHYSICAL_BOUNDS['temp_c'])
    wind = _finite_float(wind_ms, bounds=_PHYSICAL_BOUNDS['wind_ms'])
    if t is None or wind is None or t > 10.0 or wind <= 3.0 * 0.44704:
        return None
    tf = t * 1.8 + 32.0
    v = (wind / 0.44704) ** 0.16
    chilled = 35.74 + 0.6215 * tf - 35.75 * v + 0.4275 * tf * v
    return (chilled - 32.0) / 1.8


def compute_ehf_metrics(
    daily_means_desc: Sequence[Any] | None,
    t95: float = DUCHANG_T95_MEAN_C,
    ehf_p85: float = DUCHANG_EHF_P85,
) -> dict[str, Any]:
    """Nairn (2015) 过剩热因子 EHF 计算；序列不足 33 日或含缺失时 fail-closed。"""
    t95_f = _finite_float(t95, bounds=_PHYSICAL_BOUNDS['temp_c'])
    ehf_p85_f = _finite_float(ehf_p85)
    if t95_f is None or ehf_p85_f is None or ehf_p85_f <= 0:
        raise ValueError('t95 须为合法温度，ehf_p85 须为正有限数')

    required_days = 33
    if not isinstance(daily_means_desc, Sequence) or isinstance(daily_means_desc, (str, bytes)):
        return {
            'status': 'insufficient_history',
            'ehf': None,
            'ehf_positive': None,
            'ehi_sig': None,
            'ehi_accl': None,
            'ehf_severity': None,
            't95': t95_f,
            'history_days': 0,
            'required_days': required_days,
        }

    window = list(daily_means_desc[:required_days])
    parsed = [_finite_float(val, bounds=_PHYSICAL_BOUNDS['temp_c']) for val in window]
    valid_count = sum(1 for val in parsed if val is not None)
    if len(parsed) < required_days or any(val is None for val in parsed):
        return {
            'status': 'insufficient_history',
            'ehf': None,
            'ehf_positive': None,
            'ehi_sig': None,
            'ehi_accl': None,
            'ehf_severity': None,
            't95': t95_f,
            'history_days': valid_count,
            'required_days': required_days,
        }

    t3 = sum(parsed[:3]) / 3.0
    t30 = sum(parsed[3:33]) / 30.0
    ehi_sig = t3 - t95_f
    ehi_accl = t3 - t30
    ehf_raw = ehi_sig * max(1.0, ehi_accl)
    ehf_pos = max(0.0, ehi_sig) * max(1.0, ehi_accl)
    ehf_severity = external_goalpost_normalize(ehf_pos, 0.0, ehf_p85_f)
    return {
        'status': 'ok',
        'ehf': ehf_pos,
        'ehf_positive': ehf_pos,
        'ehf_raw': ehf_raw,
        'ehi_sig': ehi_sig,
        'ehi_accl': ehi_accl,
        'ehf_severity': ehf_severity,
        't3_mean': t3,
        't30_mean': t30,
        't95': t95_f,
        'history_days': len(daily_means_desc),
        'required_days': required_days,
    }


def compute_tv_0_1(
    today_min: Any,
    today_max: Any,
    prev_min: Any,
    prev_max: Any,
) -> float | None:
    """Guo (2016) 温度变异性 TV_{0-1} = SD(Tmin_t, Tmax_t, Tmin_{t-1}, Tmax_{t-1})。"""
    t0_min = _finite_float(today_min, bounds=_PHYSICAL_BOUNDS['temp_c'])
    t0_max = _finite_float(today_max, bounds=_PHYSICAL_BOUNDS['temp_c'])
    t1_min = _finite_float(prev_min, bounds=_PHYSICAL_BOUNDS['temp_c'])
    t1_max = _finite_float(prev_max, bounds=_PHYSICAL_BOUNDS['temp_c'])
    if None in (t0_min, t0_max, t1_min, t1_max):
        return None
    if t0_max < t0_min or t1_max < t1_min:
        return None
    vals = (t0_min, t0_max, t1_min, t1_max)
    mean_v = sum(vals) / 4.0
    var_v = sum((x - mean_v) ** 2 for x in vals) / 3.0
    return float(math.sqrt(var_v))


def compute_hot_night_excess(
    tmin_c: Any,
    baseline_p75: float = DUCHANG_HOT_NIGHT_P75_C,
    baseline_p99: float = DUCHANG_HOT_NIGHT_P99_C,
) -> float | None:
    """统一热夜超额指数（默认使用外部目标柱 24.0–29.0°C 取代三套冲突硬编码）。"""
    tmin = _finite_float(tmin_c, bounds=_PHYSICAL_BOUNDS['temp_c'])
    if tmin is None:
        return None
    return external_goalpost_normalize(tmin, baseline_p75, baseline_p99, invert=False, clip=True)


def compute_air_quality_hazard(
    aqi: Any = None,
    pm25: Any = None,
    *,
    air_quality_available: bool = False,
    is_forecast: bool = False,
) -> dict[str, Any]:
    """空气污染归一化分量（预报或缺新鲜实况时 fail-closed 剔除，绝不填 50）。"""
    if is_forecast:
        return {'h_air': None, 'included': False, 'air_quality_mode': 'unavailable_forecast'}
    if air_quality_available is not True:
        return {'h_air': None, 'included': False, 'air_quality_mode': 'unavailable'}

    aqi_f = _finite_float(aqi, bounds=_PHYSICAL_BOUNDS['aqi'])
    pm25_f = _finite_float(pm25, bounds=_PHYSICAL_BOUNDS['pm25'])
    if aqi_f is None and pm25_f is None:
        return {'h_air': None, 'included': False, 'air_quality_mode': 'unavailable'}

    candidates: list[float] = []
    if pm25_f is not None:
        # Stieb (2008) 连续指数超额相对 CN-MEE 重污染锚点归一化
        excess_pm = max(0.0, pm25_f - DUCHANG_AIR_PM25_LOW)
        denom = math.exp(STIEB_PM25_BETA * (DUCHANG_AIR_PM25_HIGH - DUCHANG_AIR_PM25_LOW)) - 1.0
        stieb_norm = _clip((math.exp(STIEB_PM25_BETA * excess_pm) - 1.0) / denom, 0.0, 1.0)
        candidates.append(stieb_norm)
    if aqi_f is not None:
        aqi_norm = external_goalpost_normalize(aqi_f, DUCHANG_AIR_AQI_LOW, DUCHANG_AIR_AQI_HIGH)
        if aqi_norm is not None:
            candidates.append(aqi_norm)

    if not candidates:
        return {'h_air': None, 'included': False, 'air_quality_mode': 'unavailable'}
    return {
        'h_air': max(candidates),
        'included': True,
        'air_quality_mode': 'observed',
    }


def _resolve_heat_component(
    *,
    temp_c: float | None,
    tmax_c: float | None,
    rh_pct: float | None,
    wind_ms: float | None,
    daily_means_desc: Sequence[Any] | None,
    is_forecast: bool,
) -> tuple[float | None, float | None, dict[str, Any] | None, str, str | None]:
    """取同一热分量内最强的当时信号或日最高温，不把晨间湿度搬到午后。"""
    candidates = []
    apt = None
    if temp_c is not None:
        dry = external_goalpost_normalize(temp_c, 28.0, 39.0)
        candidates.append((dry, 'dry_bulb_only', 'forecast_temperature' if is_forecast else 'current_temperature'))
        # 日预报的湿度、风速与气温通常不是同一时刻，不据此拼出体感温度。
        if not is_forecast:
            apt = apparent_temperature_c(temp_c, rh_pct, wind_ms)
            if apt is not None:
                observed = external_goalpost_normalize(apt, DUCHANG_HEAT_APT_P50_C, DUCHANG_HEAT_APT_P99_C)
                candidates.append((observed, 'apparent_temperature_no_radiation', 'apparent_temperature'))
            else:
                index = rothfusz_heat_index_c(temp_c, rh_pct)
                if index['domain_valid']:
                    observed = external_goalpost_normalize(index['heat_index_c'], 30.0, 44.0)
                    candidates.append((observed, 'rothfusz_heat_index_fallback', 'heat_index'))
                elif index['reason'] == 'outside_display_range':
                    # 极端组合不显示外推体感值，保留最高档的核对提醒，避免刚越界就降级。
                    candidates.append((1.0, 'outside_display_range', 'extreme_combination'))
    if tmax_c is not None:
        candidates.append((external_goalpost_normalize(tmax_c, 28.0, 39.0), 'daily_maximum_dry_bulb', 'forecast_high'))
    if not candidates:
        return None, None, None, 'unavailable', None

    h_heat, thermal_mode, heat_source = max(candidates, key=lambda candidate: candidate[0])
    ehf = compute_ehf_metrics(daily_means_desc) if daily_means_desc is not None else None
    if ehf and ehf['status'] == 'ok' and ehf['ehf_severity'] > h_heat:
        h_heat = 0.80 * h_heat + 0.20 * ehf['ehf_severity']
        ehf['used'] = True
    return h_heat, apt, ehf, thermal_mode, heat_source


def compute_layer1_weather_hazard(
    temp_c: Any = None,
    tmax_c: Any = None,
    tmin_c: Any = None,
    rh_pct: Any = None,
    wind_ms: Any = None,
    prev_tmin_c: Any = None,
    prev_tmax_c: Any = None,
    daily_means_desc: Sequence[Any] | None = None,
    aqi: Any = None,
    pm25: Any = None,
    *,
    air_quality_available: bool = False,
    is_forecast: bool = False,
    is_mock: bool = False,
) -> dict[str, Any]:
    """Layer 1 气象多灾害凸包络 + 昼夜协同聚合（输出 H_t ∈ [0, 1]）。"""
    if is_mock is not False or type(is_forecast) is not bool:
        return {
            'status': 'unavailable',
            'reason': 'mock_weather_rejected',
            'H_t': None,
            'hazard_score': None,
            'hazard_score_100': None,
            'components': {},
            'air_quality_mode': 'unavailable_forecast' if is_forecast else 'unavailable',
        }

    def _parse_optional(val: Any, bound_key: str) -> tuple[bool, float | None]:
        if val is None:
            return True, None
        parsed = _finite_float(val, bounds=_PHYSICAL_BOUNDS[bound_key])
        return (parsed is not None), parsed

    ok_t, t_f = _parse_optional(temp_c, 'temp_c')
    ok_tmax, tmax_f = _parse_optional(tmax_c, 'temp_c')
    ok_tmin, tmin_f = _parse_optional(tmin_c, 'temp_c')
    ok_rh, rh_f = _parse_optional(rh_pct, 'rh_pct')
    ok_wind, wind_f = _parse_optional(wind_ms, 'wind_ms')
    if not (ok_t and ok_tmax and ok_tmin and ok_rh and ok_wind):
        return {
            'status': 'invalid_input',
            'reason': 'non_finite_or_out_of_range',
            'H_t': None,
            'hazard_score': None,
            'hazard_score_100': None,
            'components': {},
            'air_quality_mode': 'unavailable_forecast' if is_forecast else 'unavailable',
        }
    if tmax_f is not None and tmin_f is not None and tmax_f < tmin_f:
        return {
            'status': 'invalid_input',
            'reason': 'tmax_below_tmin',
            'H_t': None,
            'hazard_score': None,
            'hazard_score_100': None,
            'components': {},
            'air_quality_mode': 'unavailable_forecast' if is_forecast else 'unavailable',
        }

    h_heat, apt, ehf_metrics, thermal_mode, heat_source = _resolve_heat_component(
        temp_c=t_f,
        tmax_c=tmax_f,
        is_forecast=is_forecast,
        rh_pct=rh_f,
        wind_ms=wind_f,
        daily_means_desc=daily_means_desc,
    )
    if h_heat is None:
        return {
            'status': 'unavailable',
            'reason': 'missing_temperature_input',
            'H_t': None,
            'hazard_score': None,
            'hazard_score_100': None,
            'components': {},
            'air_quality_mode': 'unavailable_forecast' if is_forecast else 'unavailable',
        }

    components: dict[str, float] = {'heat': h_heat}

    # 不能用较暖的日最低预报覆盖更冷的实时测量，也不把当前风速配给预报最低温。
    chill = None if is_forecast else wind_chill_c(t_f, wind_f)
    cold_candidates = {
        'forecast_temperature' if is_forecast else 'current_temperature': t_f,
        'forecast_low': tmin_f,
        'wind_chill': chill,
    }
    cold_source = min(
        (k for k, v in cold_candidates.items() if v is not None),
        key=cold_candidates.get, default=None,
    )
    t_for_cold = cold_candidates.get(cold_source)
    h_cold = external_goalpost_normalize(t_for_cold, DUCHANG_COLD_TMIN_P01_C, DUCHANG_COLD_TMIN_P50_C, invert=True)
    if h_cold is not None:
        components['cold'] = h_cold

    h_night = compute_hot_night_excess(tmin_f) if tmin_f is not None else None
    if h_night is not None:
        components['night'] = h_night

    tv = compute_tv_0_1(tmin_f, tmax_f, prev_tmin_c, prev_tmax_c)
    if tv is not None:
        h_var = external_goalpost_normalize(tv, DUCHANG_TV_P50_C, DUCHANG_TV_P99_C)
        if h_var is not None:
            components['variability'] = h_var

    air_info = compute_air_quality_hazard(
        aqi=aqi,
        pm25=pm25,
        air_quality_available=air_quality_available,
        is_forecast=is_forecast,
    )
    if air_info['included'] and air_info['h_air'] is not None:
        components['air'] = float(air_info['h_air'])

    vals = list(components.values())
    max_comp = max(vals)
    synergy = 0.0
    if h_heat is not None and h_night is not None and h_heat >= 0.25 and h_night >= 0.25:
        synergy = 0.15 * min(h_heat, h_night)

    # 业务页各有四项。按已知项的固定权重计入，缺空气或日极值不可放大其余项。
    # 研究接口可同时输入空气和日际变温。两者都在时取最强四项，边界并列均分。
    # 不用整组可用项个数作分母，否则补一条低污染读数反而会消除高温信号。
    limit = min(4, len(vals))
    cutoff = sorted(vals, reverse=True)[limit - 1]
    fraction_at_cutoff = (limit - sum(v > cutoff for v in vals)) / vals.count(cutoff)
    maxima = vals.count(max_comp)
    contributions = {}
    for name, value in components.items():
        weight = 1. if value > cutoff else fraction_at_cutoff if value == cutoff else 0.
        contributions[name] = value * (.35 / 4 * weight + (.65 / maxima if value == max_comp else 0.))
    if synergy:
        contributions['synergy'] = synergy
    before_cap = math.fsum(contributions.values())
    h_t = _clip(before_cap, 0., 1.)
    return {
        'status': 'ok',
        'H_t': h_t,
        'hazard_score': h_t,
        'hazard_score_100': round(h_t * 100.0, 1),
        'components': components,
        'synergy_bonus': synergy,
        'air_quality_mode': air_info['air_quality_mode'],
        'thermal_mode': thermal_mode,
        'heat_source': heat_source,
        'cold_source': cold_source,
        'cold_reference_c': t_for_cold,
        'wind_chill_c': chill,
        'contributions_before_cap': contributions,
        'before_cap': before_cap,
        'aggregation': 'max_plus_four_fixed_terms',
        'unavailable_components': [key for key in ('heat', 'cold', 'night', 'variability' if is_forecast else 'air')
                                   if key not in components],
        'radiation_mode': 'absent_in_qweather',
        'apparent_temperature_c': apt,
        'tv_0_1': tv,
        'ehf': ehf_metrics,
    }


def build_hourly_weights(
    season: str = 'warm',
    hourly_temps: Sequence[Any] | None = None,
) -> list[float]:
    """构造 24 小时归一化权重（∑ω=1），不嵌入温度绝对幅值以防止重复计权。

    - 暖季（warm）：11–16 时热峰权重大；
    - 冷季（cold）：05–09 时清晨高血压风险窗权重大；
    - 提供 24 小时温度序列时仅提取归一化日内相对形态（平移不变）。
    """
    season_norm = str(season or 'warm').strip().lower()
    raw = [1.0] * 24

    if season_norm == 'warm':
        for h in range(24):
            if 11 <= h <= 16:
                raw[h] = 3.0
            elif h in (9, 10, 17, 18):
                raw[h] = 1.6
            else:
                raw[h] = 0.6
    elif season_norm == 'cold':
        for h in range(24):
            if 5 <= h <= 9:
                raw[h] = 3.0
            elif 18 <= h <= 22:
                raw[h] = 1.6
            elif 10 <= h <= 16:
                raw[h] = 0.7
            else:
                raw[h] = 1.0
    else:
        for h in range(24):
            raw[h] = 1.4 if (6 <= h <= 10 or 11 <= h <= 17) else 0.8

    if hourly_temps is not None and len(hourly_temps) == 24:
        parsed = [_finite_float(v, bounds=_PHYSICAL_BOUNDS['temp_c']) for v in hourly_temps]
        if all(v is not None for v in parsed):
            vals = [float(v) for v in parsed if v is not None]
            t_min = min(vals)
            t_max = max(vals)
            span = t_max - t_min
            if span > 1e-6:
                # 仅使用 [0, 1] 日内相对形态，常数平移完全不变
                for h, val in enumerate(vals):
                    rel = (val - t_min) / span
                    shape_boost = (1.0 - rel) if season_norm == 'cold' else rel
                    if season_norm == 'mild':
                        # 个人作息基线同时保留两端，不在 5°C 或 8°C 切换整日权重。
                        shape_boost = abs(2.0 * rel - 1.0)
                    raw[h] *= 0.75 + 0.50 * shape_boost

    total = sum(raw)
    return [val / total for val in raw]


def evaluate_fan_safety_quadrant(
    temp_c: Any,
    rh_pct: Any,
    age: Any = None,
    has_anticholinergic: bool = False,
    *,
    indoor_temp_c: Any = None,
    indoor_rh_pct: Any = None,
) -> dict[str, Any]:
    """保留调用接口，室外温湿度不代表卧室，年龄或药物不能推导个人安全线。

    CDC 的提示指室内低于 90°F。不同室内条件的试验结果也不同。
    https://www.cdc.gov/heat-health/about/index.html
    https://pmc.ncbi.nlm.nih.gov/articles/PMC11581471/
    https://pmc.ncbi.nlm.nih.gov/articles/PMC12121688/
    """
    indoor = _finite_float(indoor_temp_c, bounds=_PHYSICAL_BOUNDS['temp_c'])
    humidity = _finite_float(indoor_rh_pct, bounds=_PHYSICAL_BOUNDS['rh_pct'])
    result = {
        'status': 'unavailable',
        'quadrant': 'indoor_conditions_unverified',
        'fan_allowed': None,
        'fan_alone_sufficient': False,
        'skin_wetting_recommended': False,
        'cooling_site_recommended': False,
        'fan_upper_limit_c': None,
        'has_anticholinergic': has_anticholinergic if type(has_anticholinergic) is bool else None,
        'guidance_code': 'check_indoor_temperature',
        'guidance_zh': '请先核对室温和湿度。室外天气不能代表屋内，暂不建议单凭电风扇降温。',
    }
    if indoor is None:
        return result
    if indoor * 1.8 + 32.0 >= 90.0:
        result.update(
            status='ok', quadrant='hot_indoors', fan_allowed=False,
            guidance_code='indoor_heat_seek_cooler_space',
            guidance_zh='室温较高，避免用风扇降温。可使用空调或转至确认能进入的凉爽场所。',
        )
    elif humidity is not None:
        # 只提供辅助降温说明，实测低于参考线也不能承诺某位老人能安全使用。
        result.update(
            status='ok', quadrant='indoor_assistance_only',
            guidance_code='indoor_fan_adjuvant_only',
            guidance_zh='天气炎热时，风扇只能作为辅助。留意室温和身体感受，提前安排凉爽的休息环境。',
        )
    return result


def _resolve_shelter_series(
    season: str,
    indoor_cooling_code: str | None,
    indoor_heating_code: str | None,
    hourly_shelter_factors: Sequence[Any] | None,
) -> tuple[list[float], bool]:
    """构建 24 小时环境庇护系数 φ_{t,h}。"""
    if hourly_shelter_factors is not None and len(hourly_shelter_factors) == 24:
        parsed = [_finite_float(v, bounds=(0.1, 3.0)) for v in hourly_shelter_factors]
        if all(v is not None for v in parsed):
            return [float(v) for v in parsed if v is not None], True

    cooling = indoor_cooling_code if indoor_cooling_code in INDOOR_COOLING_CODES else 'unknown'
    heating = indoor_heating_code if indoor_heating_code in INDOOR_HEATING_CODES else 'unknown'
    season_norm = str(season or 'warm').strip().lower()

    if season_norm == 'cold':
        mapping = {
            'central_or_ac': 0.50,
            'electric_heater': 0.75,
            'brazier_or_coal': 1.05,
            'none': 1.30,
            'unknown': 0.95,
        }
        phi_val = mapping[heating]
        return [phi_val] * 24, heating != 'unknown'

    mapping = {
        'ac_available': 0.45,
        'fan_only': 0.90,
        'evap_or_shade': 1.00,
        'none': 1.30,
        'unknown': 0.95,
    }
    phi_val = mapping[cooling]
    return [phi_val] * 24, cooling != 'unknown'


def _resolve_activity_series(
    season: str,
    hourly_activity_factors: Sequence[Any] | None,
    agri_intensity_code: str | None,
) -> tuple[list[float], bool]:
    """构建 24 小时活动代谢倍率 κ_{t,h}。"""
    if hourly_activity_factors is not None and len(hourly_activity_factors) == 24:
        parsed = [_finite_float(v, bounds=(0.2, 4.0)) for v in hourly_activity_factors]
        if all(v is not None for v in parsed):
            return [float(v) for v in parsed if v is not None], True

    agri_map = {
        'rest': 0.70,
        'light': 1.10,
        'moderate': 1.40,
        'heavy': 1.75,
        'peak_agri': 1.85,
    }
    agri_key = str(agri_intensity_code or '').strip().lower()
    if agri_key in agri_map:
        peak_kappa = agri_map[agri_key]
        season_norm = str(season or 'warm').strip().lower()
        series = [0.65] * 24
        active_hours = range(5, 11) if season_norm == 'cold' else range(7, 18)
        for h in active_hours:
            series[h] = peak_kappa
        return series, True

    # 未提供作息/农活时使用中性常规基线廓线（standard_baseline）
    baseline = [0.60 if (h < 6 or h >= 22) else 0.95 for h in range(24)]
    return baseline, False


def _compute_rolling_sleep_deficit(
    season: str,
    sleep_deficit_3d: Sequence[Any] | None,
    recent_tmin_desc: Sequence[Any] | None,
) -> tuple[float, bool]:
    """计算滚动 3 日夜间恢复赤字 L_{sleep,t} ∈ [0, 1]。"""
    deficits: list[float] = []
    if sleep_deficit_3d is not None:
        for val in list(sleep_deficit_3d)[:3]:
            parsed = _finite_float(val, bounds=(0.0, 1.0))
            if parsed is not None:
                deficits.append(parsed)
    elif recent_tmin_desc is not None:
        season_norm = str(season or 'warm').strip().lower()
        for tmin_val in list(recent_tmin_desc)[:3]:
            if season_norm == 'cold':
                d_val = external_goalpost_normalize(tmin_val, -5.0, 10.0, invert=True)
            else:
                d_val = compute_hot_night_excess(tmin_val)
            if d_val is not None:
                deficits.append(d_val)

    if not deficits:
        return 0.0, False
    if len(deficits) == 1:
        return _clip(deficits[0], 0.0, 1.0), True

    lag_weights = [math.exp(-0.5 * k) for k in range(1, len(deficits))]
    lag_sum = sum(lag_weights)
    lag_avg = sum(w * v for w, v in zip(lag_weights, deficits[1:])) / lag_sum
    return _clip(0.65 * deficits[0] + 0.35 * lag_avg, 0.0, 1.0), True


def compute_layer2_exposure_modulation(
    *,
    season: str = 'warm',
    hourly_weights: Sequence[Any] | None = None,
    hourly_temps: Sequence[Any] | None = None,
    hourly_activity_factors: Sequence[Any] | None = None,
    hourly_shelter_factors: Sequence[Any] | None = None,
    indoor_cooling_code: str | None = None,
    indoor_heating_code: str | None = None,
    agri_intensity_code: str | None = None,
    sleep_deficit_3d: Sequence[Any] | None = None,
    recent_tmin_desc: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Layer 2 作息与农业逐时暴露调制（输出 E_tilde ∈ [0, 1]）。"""
    weights: list[float]
    if hourly_weights is not None and len(hourly_weights) == 24:
        parsed_w = [_finite_float(w, bounds=(0.0, 1.0)) for w in hourly_weights]
        if all(w is not None for w in parsed_w) and sum(w for w in parsed_w if w is not None) > 0:
            w_vals = [float(w) for w in parsed_w if w is not None]
            w_sum = sum(w_vals)
            weights = [w / w_sum for w in w_vals]
        else:
            weights = build_hourly_weights(season=season, hourly_temps=hourly_temps)
    else:
        weights = build_hourly_weights(season=season, hourly_temps=hourly_temps)

    kappa, has_custom_act = _resolve_activity_series(
        season, hourly_activity_factors, agri_intensity_code
    )
    phi, has_custom_shelter = _resolve_shelter_series(
        season, indoor_cooling_code, indoor_heating_code, hourly_shelter_factors
    )

    diurnal_dose = sum(w * k * p for w, k, p in zip(weights, kappa, phi))
    dose_goalpost = EXTERNAL_GOALPOSTS['diurnal_dose']
    e_diurnal = external_goalpost_normalize(
        diurnal_dose,
        dose_goalpost['low'],
        dose_goalpost['high'],
    )
    e_diurnal_f = float(e_diurnal if e_diurnal is not None else 0.0)

    l_sleep, has_sleep_deficit = _compute_rolling_sleep_deficit(
        season, sleep_deficit_3d, recent_tmin_desc
    )
    e_tilde = _convex_envelope_2(e_diurnal_f, l_sleep)

    if has_custom_act or has_custom_shelter or has_sleep_deficit:
        exposure_mode = 'personalized_modulation'
    else:
        exposure_mode = 'standard_baseline'

    return {
        'status': 'ok',
        'E_tilde': e_tilde,
        'exposure_score': e_tilde,
        'diurnal_dose': diurnal_dose,
        'diurnal_exposure': e_diurnal_f,
        'sleep_deficit': l_sleep,
        'hourly_weights': weights,
        'exposure_mode': exposure_mode,
    }


def checked_medication_codes(raw_codes: Any) -> tuple[str, list[str]]:
    """只认封闭代码。冲突、非法项整组待核，不保留或返回任何未知原文。"""
    if raw_codes is None:
        return 'unassessed', []
    if not isinstance(raw_codes, (list, tuple, set, frozenset)):
        return 'needs_review', []
    codes: list[str] = []
    for value in raw_codes:
        if not isinstance(value, str) or value.strip() not in MEDICATION_CLASS_CODES:
            return 'needs_review', []
        code = value.strip()
        if code not in codes:
            codes.append(code)
    if not codes:
        return 'unassessed', []
    if 'NONE' in codes:
        return ('none_reported', codes) if codes == ['NONE'] else ('needs_review', [])
    return 'assessed', codes


def _build_static_med_prep_alerts(
    storage_code: str,
    supply_code: str,
    review_code: str,
    *,
    needs_review: bool,
    combination: str,
) -> list[dict[str, str]]:
    """保管、取药、复核可独立提出，不推断实际用药、药品状态或服用时间。

    参考 https://sps.nhs.uk/articles/managing-temperature-excursions/
    https://www.cdc.gov/prepare-your-health/take-action/prescriptions.html
    """
    alerts: list[dict[str, str]] = []

    def add(code: str, level: str, title: str, message: str):
        alerts.append({
            'code': code,
            'level': level,
            'title': title,
            'guidance': message,
            'message': message + _MED_SAFETY_FOOTER,
        })

    if needs_review:
        add('MED_INPUT_REVIEW', 'medium', '请核对选项',
            '部分用药选项无法确认，请重新核对。')
    if supply_code == 'lt_7d':
        add('SUPPLY_BUFFER_LT_7D', 'high', '曾填余药不足 7 天',
            '请核对现在的余量，提前和药房确认取药时间。需要时请家人帮忙。')
    elif supply_code == '7_to_13d':
        add('SUPPLY_BUFFER_7_TO_13D', 'low', '曾填余药 7–13 天',
            '请核对现在的余量和下次取药安排。')

    if storage_code == 'uncooled_high_heat':
        add('STORAGE_HIGH_HEAT_RISK', 'medium', '存放处可能过热',
            '请对照药品说明书。如存放或运输时可能受热，请向药师说明情况和时长。')
    elif storage_code == 'evap_clay_pot':
        add('STORAGE_EVAP_HUMIDITY_LIMIT', 'medium', '核对储存条件',
            '室外湿度无法说明罐内温度。请按药品说明书核对，有疑问请咨询药师。')
    elif storage_code == 'unheated_frost_risk':
        add('STORAGE_FROST_RISK', 'medium', '存放处可能过冷',
            '请对照药品说明书。如存放或运输时可能受冻，请向药师说明情况和时长。')

    if review_code == 'pending_review':
        add('CLIMATE_MED_REVIEW_PENDING', 'medium', '请核对用药安排',
            '已选待复核。请和医生或药师核对换季或出行时的用药安排。')
    if combination in ('two_classes_selected', 'three_classes_selected'):
        count = '三' if combination == 'three_classes_selected' else '两'
        add('MED_COMBINATION_REVIEW', 'medium', '请和药师核对所选类别',
            f'勾选了{count}类需核对的药物。请和医生或药师确认实际用药情况。')
    return alerts


def compute_layer3_vulnerability(
    v_phys: Any,
    medication_class_codes: Sequence[str] | None = None,
    *,
    med_storage_env_code: str | None = None,
    med_supply_buffer_code: str | None = None,
    med_climate_review_code: str | None = None,
    invalid_medication_selection: bool = False,
    v_med_prep_override: float | None = None,
    season: str = 'warm',
    h_heat: float | None = None,
    h_cold: float | None = None,
    rh_pct: Any = None,
) -> dict[str, Any]:
    """Layer 3 单层生理基线与闭合编码药物正交脆弱度（V_i ∈ [0, 1]）。

    只区分勾选类别，不假设同时服药。储运和余药由清单独立处理。
    保留旧的覆盖值、湿度参数供调用兼容，不据此改变个人敏感度。
    """
    del v_med_prep_override, rh_pct
    phys_parsed = _finite_float(v_phys, bounds=(0.0, 1.0))
    phys_assessed = phys_parsed is not None
    v_phys_val = phys_parsed if phys_parsed is not None else 0.0

    med_profile_status, valid_codes = checked_medication_codes(medication_class_codes)
    if invalid_medication_selection:
        med_profile_status, valid_codes = 'needs_review', []
    active_codes = set(valid_codes) - {'NONE'}
    needs_review = med_profile_status == 'needs_review'

    def closed_option(value, allowed):
        nonlocal needs_review
        if value is None or value == '':
            return 'unknown'
        if isinstance(value, str) and value in allowed:
            return value
        needs_review = True
        return 'unknown'

    storage_code = closed_option(med_storage_env_code, MED_STORAGE_ENV_CODES)
    supply_code = closed_option(med_supply_buffer_code, MED_SUPPLY_BUFFER_CODES)
    review_code = closed_option(med_climate_review_code, MED_CLIMATE_REVIEW_CODES)

    # 计算药物边际生理脆弱度（仅 assessed 时计算）
    warm_raw = 0.0
    cold_raw = 0.0
    combination = 'not_selected' if med_profile_status in ('assessed', 'none_reported') else 'unknown'
    if med_profile_status == 'assessed':
        for code in sorted(active_codes):
            warm_raw += _WARM_MED_MARGINAL_WEIGHTS.get(code, 0.0)
            cold_raw += _COLD_MED_MARGINAL_WEIGHTS.get(code, 0.0)
        if active_codes & _COLD_BP_MED_CODES:
            cold_raw += 0.15
        # 两项和三项分别提示核对。未验证具体用药和同时性，不额外叠加交互分。
        # https://doi.org/10.1136/bmj.e8525 、https://doi.org/10.1038/ki.2015.101
        if 'MED_NSAID' in active_codes:
            partners = active_codes & {'MED_DIURETIC', 'MED_RAAS'}
            if len(partners) == 2:
                combination = 'three_classes_selected'
            elif len(partners) == 1:
                combination = 'two_classes_selected'

    warm_med = _clip(warm_raw, 0.0, 1.0)
    cold_med = _clip(cold_raw, 0.0, 1.0)
    season_norm = str(season or 'warm').strip().lower()
    if season_norm == 'auto':
        h_h = _finite_float(h_heat, bounds=(0.0, 1.0)) or 0.0
        h_c = _finite_float(h_cold, bounds=(0.0, 1.0)) or 0.0
        # 两个方向各自受对应信号限制。加强一侧不能清除另一侧已经出现的准备项。
        v_med_physio = max(min(warm_med, h_h), min(cold_med, h_c))
    elif season_norm == 'cold':
        v_med_physio = cold_med
    elif season_norm == 'all':
        v_med_physio = max(warm_med, cold_med)
    else:
        v_med_physio = warm_med

    static_alerts = _build_static_med_prep_alerts(
        storage_code, supply_code, review_code,
        needs_review=needs_review, combination=combination,
    )
    # 储运、取药需求不改变生理基线。保留旧字段，表示这部分不参与打分。
    v_med = v_med_physio
    v_i = max(v_phys_val, _convex_envelope_2(v_phys_val, v_med)) if phys_assessed else None

    return {
        'status': 'ok' if phys_assessed else 'unavailable',
        'V_i': v_i,
        'vulnerability_score': v_i,
        'v_phys': phys_parsed,
        'phys_assessed': phys_assessed,
        'v_med': v_med,
        'v_med_physio': v_med_physio,
        'med_warm_reference': warm_med,
        'med_cold_reference': cold_med,
        'med_weather_limited': season_norm == 'auto',
        'v_med_prep': 0.0,
        'med_prep_used_in_score': False,
        'med_input_needs_review': needs_review,
        'medication_combination': combination,
        'med_profile_status': med_profile_status,
        'active_medication_codes': sorted(active_codes),
        'rejected_medication_codes': [],
        'triple_whammy_detected': combination == 'three_classes_selected',
        'has_anticholinergic': 'MED_ANTICHOLINERGIC' in active_codes,
        'static_med_prep_alerts': static_alerts,
    }


def _score_to_tier(score_100: float, tier_thresholds: Sequence[float]) -> int:
    tier = 0
    for threshold in tier_thresholds:
        if score_100 >= threshold:
            tier += 1
    return tier


def _cap_severity_to_tier(cap_severity: str | None, max_tier: int = 4) -> tuple[int, str]:
    if not cap_severity:
        return 0, 'Unknown'
    raw = str(cap_severity).strip()
    lowered = raw.lower()
    mapped_0_4 = _CAP_SEVERITY_FLOOR_0_4.get(lowered, 0)
    canonical_map = {4: 'Extreme', 3: 'Severe', 2: 'Moderate', 1: 'Minor', 0: 'Unknown'}
    tier = min(max_tier, mapped_0_4) if max_tier >= 4 else min(max_tier, max(0, mapped_0_4 - 1) if mapped_0_4 > 1 else mapped_0_4)
    if max_tier == 3 and mapped_0_4 >= 3:
        tier = 3 if mapped_0_4 == 4 else 2
    return tier, canonical_map[mapped_0_4]


def apply_cap_idempotent_gate(
    score: Any = None,
    cap_severity: str | None = None,
    *,
    base_tier: int | None = None,
    tier_thresholds: tuple[float, ...] = (20.0, 40.0, 60.0, 80.0),
) -> dict[str, Any]:
    """WMO-No. 1150 幂等 CAP 门控：FinalTier = max(Tier(Score), Gate_CAP(Severity))。"""
    max_tier = len(tier_thresholds)
    cap_tier, canonical_cap = _cap_severity_to_tier(cap_severity, max_tier=max_tier)

    score_f = _finite_float(score, bounds=(0.0, 100.0))
    if score_f is not None:
        score_tier = _score_to_tier(score_f, tier_thresholds)
    elif base_tier is not None and isinstance(base_tier, int) and not isinstance(base_tier, bool):
        score_tier = max(0, min(max_tier, base_tier))
    else:
        score_tier = None

    if score_tier is None and cap_tier == 0:
        return {
            'status': 'unavailable',
            'score_tier': None,
            'cap_tier': 0,
            'cap_severity': canonical_cap,
            'final_tier': None,
            'cap_upgraded': False,
        }

    effective_score_tier = 0 if score_tier is None else score_tier
    final_tier = max(effective_score_tier, cap_tier)
    return {
        'status': 'ok',
        'score_tier': score_tier,
        'cap_tier': cap_tier,
        'cap_severity': canonical_cap,
        'final_tier': final_tier,
        'cap_upgraded': cap_tier > effective_score_tier,
    }


def _validate_three_weights(weights: Sequence[float]) -> tuple[float, float, float]:
    if len(weights) != 3:
        raise ValueError('Layer 5 权重必须为 3 元组')
    parsed = [_finite_float(w) for w in weights]
    if any(w is None or w <= 0 for w in parsed):
        raise ValueError('Layer 5 各权重必须为正有限数')
    w_vals = [float(w) for w in parsed if w is not None]
    total = sum(w_vals)
    if not math.isfinite(total):
        raise ValueError('Layer 5 权重总和超界')
    return (w_vals[0] / total, w_vals[1] / total, w_vals[2] / total)


def _compute_layer5_geometric_score(
    h_t: Any,
    e_dim: Any,
    v_dim: Any,
    weights: Sequence[float],
) -> tuple[float | None, float | None, float | None]:
    h_f = _finite_float(h_t, bounds=(0.0, 1.0))
    if h_f is None:
        return None, None, None
    e_f = _finite_float(e_dim, bounds=(0.0, 1.0))
    v_f = _finite_float(v_dim, bounds=(0.0, 1.0))
    if e_f is None or v_f is None:
        return None, None, None
    e_val, v_val = e_f, v_f

    w_h, w_e, w_v = _validate_three_weights(weights)
    g_min = (0.30 ** w_h) * (0.40 ** w_e) * (0.40 ** w_v)
    g_val = ((0.30 + 0.70 * h_f) ** w_h) * ((0.40 + 0.60 * e_val) ** w_e) * ((0.40 + 0.60 * v_val) ** w_v)
    rescaled = (g_val - g_min) / (1.0 - g_min)
    score_100 = 100.0 * _clip(max(0.85 * h_f, rescaled), 0.0, 1.0)
    return score_100, g_val, g_min


def compute_layer5_aps(
    h_t: Any,
    e_tilde: Any = None,
    v_i: Any = None,
    *,
    weights: Sequence[float] = (0.45, 0.25, 0.30),
    cap_severity: str | None = None,
    tier_thresholds: tuple[float, ...] = (20.0, 40.0, 60.0, 80.0),
) -> dict[str, Any]:
    """Layer 5 个体探索性行动优先级评分（APS_{i,t} ∈ [0, 100]），严格描述性。"""
    score_100, g_val, g_min = _compute_layer5_geometric_score(h_t, e_tilde, v_i, weights)
    if score_100 is None:
        return {
            'status': 'unavailable',
            'aps_score': None,
            'final_tier': None,
            'score_role': 'exploratory_action_priority',
            'score_label': '探索性行动优先级评分',
            'disclaimer': '仅供行动优先级参考，不代表个体患病概率或临床诊断。',
        }

    gate = apply_cap_idempotent_gate(
        score=score_100,
        cap_severity=cap_severity,
        tier_thresholds=tier_thresholds,
    )
    return {
        'status': 'ok',
        'aps_score': round(score_100, 2),
        'aps_score_raw': score_100,
        'geometric_index': g_val,
        'geometric_min': g_min,
        'physical_floor_100': round(85.0 * float(h_t), 2),
        'score_tier': gate['score_tier'],
        'cap_tier': gate['cap_tier'],
        'cap_severity': gate['cap_severity'],
        'final_tier': gate['final_tier'],
        'cap_upgraded': gate['cap_upgraded'],
        'score_role': 'exploratory_action_priority',
        'score_label': '探索性行动优先级评分',
        'disclaimer': '仅供行动优先级参考，不代表个体患病概率或临床诊断。',
    }


def compute_layer5_sys_prep(
    h_t: Any,
    e_pop_tilde: Any = None,
    s_sys: Any = None,
    *,
    p_surge: Any = None,
    lcc: Any = None,
    weights: Sequence[float] = (0.45, 0.25, 0.30),
    cap_severity: str | None = None,
    tier_thresholds: tuple[float, ...] = (20.0, 40.0, 60.0, 80.0),
) -> dict[str, Any]:
    """Layer 5 医疗系统与社区提前备勤触发评分（SysPrep ∈ [0, 100]，严禁混入个人档案）。"""
    s_sys_val = _finite_float(s_sys, bounds=(0.0, 1.0))
    if s_sys is None and p_surge is not None:
        p_f = _finite_float(p_surge, bounds=(0.0, 1.0))
        lcc_f = _finite_float(lcc, bounds=(0.0, 1.0))
        if p_f is not None and lcc_f is not None:
            s_sys_val = _clip(0.70 * p_f + 0.30 * lcc_f, 0.0, 1.0)

    score_100, g_val, g_min = _compute_layer5_geometric_score(h_t, e_pop_tilde, s_sys_val, weights)
    if score_100 is None:
        return {
            'status': 'unavailable',
            'sys_prep_score': None,
            's_sys': s_sys_val,
            'final_tier': None,
            'score_role': 'exploratory_system_preparedness',
            'score_label': '县域医疗系统提前备勤触发评分',
            'disclaimer': '仅作群体级提前备勤参考，不含个人健康档案，不构成医疗诊断。',
        }

    gate = apply_cap_idempotent_gate(
        score=score_100,
        cap_severity=cap_severity,
        tier_thresholds=tier_thresholds,
    )
    return {
        'status': 'ok',
        'sys_prep_score': round(score_100, 2),
        's_sys': s_sys_val,
        'geometric_index': g_val,
        'geometric_min': g_min,
        'score_tier': gate['score_tier'],
        'cap_tier': gate['cap_tier'],
        'cap_severity': gate['cap_severity'],
        'final_tier': gate['final_tier'],
        'cap_upgraded': gate['cap_upgraded'],
        'score_role': 'exploratory_system_preparedness',
        'score_label': '县域医疗系统提前备勤触发评分',
        'disclaimer': '仅作群体级提前备勤参考，不含个人健康档案，不构成医疗诊断。',
    }


def _fit_ols_slope_intercept(xs: Sequence[float], ys: Sequence[float]) -> tuple[float, float]:
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx <= 1e-12:
        return 0.0, mean_y
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = mean_y - slope * mean_x
    return slope, intercept


def _resolve_water_lst_fit(
    fit_x: Sequence[float],
    fit_y: Sequence[float],
    slope: float | None,
) -> tuple[float, float, float]:
    fitted_slope, intercept = (
        (float(slope), 0.0)
        if slope is not None
        else _fit_ols_slope_intercept(fit_x, fit_y)
    )
    return fitted_slope, intercept, min(0.0, fitted_slope)


def adjust_poyang_water_lst(
    records_or_lst: Sequence[Mapping[str, Any]] | Sequence[float] | float | int,
    water_pct: Sequence[float] | float | int | None = None,
    *,
    slope: float | None = None,
    shoreline_threshold_pct: float = 20.0,
) -> dict[str, Any]:
    """保留旧水面试算作敏感性对照，只在可比范围内拟合。主图不使用它。"""
    threshold = _finite_float(shoreline_threshold_pct, bounds=(0, 100))
    coefficient = _finite_float(slope) if slope is not None else None
    if threshold is None or (slope is not None and coefficient is None):
        raise ValueError('水面试算参数无效')
    common = {'used_for_primary': False, 'status': 'unavailable'}
    scalar = type(records_or_lst) in (float, int)
    if scalar:
        # 一个像元不能拟合斜率，旧版的县域斜率也不自动外推。
        lst = _finite_float(records_or_lst, bounds=(-50, 80))
        water = _finite_float(water_pct, bounds=(0, 100))
        result = dict(common, lst_raw_c=lst, lst_water_adjusted_c=None, water_correction_delta_c=None,
                      poyang_shoreline_flag=water is not None and water >= threshold)
        if lst is None or water is None or water >= 50 or coefficient is None:
            return result
        delta = -min(0., coefficient) * water
        if not math.isfinite(delta):
            raise ValueError('水面试算超界')
        return dict(result, status='ok', lst_water_adjusted_c=round(lst + delta, 4),
                    water_correction_delta_c=round(delta, 4), water_slope=coefficient,
                    effective_slope=min(0., coefficient))

    if not isinstance(records_or_lst, Sequence) or isinstance(records_or_lst, (str, bytes)):
        raise TypeError('records_or_lst 须为数值或序列')
    rows = list(records_or_lst)
    paired = water_pct is not None
    if paired:
        if not isinstance(water_pct, Sequence) or isinstance(water_pct, (str, bytes)) or len(water_pct) != len(rows):
            raise ValueError('lst 序列与 water_pct 序列长度必须一致')
        # 无人口信息的等长数组只计算物理量对照，不能转为评分格。
        pairs = list(zip(water_pct, rows, strict=True))
    else:
        if not all(isinstance(item, Mapping) for item in rows):
            raise TypeError('网格记录须为字典')
        pairs = [(p.get('permanent_water_pct'), p.get('q3_lst_c_mean')) for p in rows]
    valid = []
    for i, (w, t) in enumerate(pairs):
        if (not paired and spatial.status(rows[i]) != 'eligible') or not (
                type(w) in (float, int) and 0 <= w < 50 and type(t) in (float, int) and -50 <= t <= 80):
            continue
        valid.append((w, t))
    if not valid or (coefficient is None and len(set(w for w, _ in valid)) < 2):
        return dict(common, reason='insufficient_water_variation', adjusted_cells=[], adjusted_values=[])
    fitted, intercept, effective = _resolve_water_lst_fit([w for w, _ in valid], [t for _, t in valid], coefficient)
    result = dict(common, status='ok', slope=fitted, intercept=intercept, effective_slope=effective,
                  fitted_count=len(valid), shoreline_count=sum(w >= threshold for w, _ in valid))
    trials = [adjust_poyang_water_lst(t, w, slope=fitted, shoreline_threshold_pct=threshold)
              if type(t) in (float, int) and type(w) in (float, int) else None for w, t in pairs]
    if paired:
        result['adjusted_values'] = [trial['lst_water_adjusted_c'] if trial else None for trial in trials]
    else:
        adjusted = []
        for row, trial in zip(rows, trials, strict=True):
            allowed = trial and spatial.status(row) == 'eligible'
            adjusted.append(dict(row, lst_water_adjusted_c=trial['lst_water_adjusted_c'] if allowed else None,
                                 water_correction_delta_c=trial['water_correction_delta_c'] if allowed else None,
                                 poyang_shoreline_flag=bool(trial and trial['poyang_shoreline_flag']),
                                 water_trial_used_for_primary=False))
        result['adjusted_cells'] = adjusted
    return result


def _score_single_spatial_cell(cell: Mapping[str, Any]) -> dict[str, Any]:
    """从同一格的原始白天、经核验的夜间与 ASPECT 量档重算，禁止水温外推、人口替代和路程加分。"""
    state = spatial.status(cell)
    result = dict(status='unavailable', comparison_status=state, HVI_intensity=None, Risk_burden=None,
                  hvi_intensity=None, risk_burden=None, hvi_intensity_score=None, risk_burden_score=None,
                  E_score=None, S_rate=None, A_capacity=None, A_deficit=None, surface01=None, amount01=None,
                  pop_count_is_proxy=None, accessibility_used=False, water_trial_used_for_primary=False)
    if state != 'eligible':
        return result
    try:
        d, t, b, v, a, m = spatial.components(cell, cell.get('night_lst_c'), cell.get('age65_amount_band'))
    except ValueError:
        return dict(result, comparison_status='incomplete')
    rate, amount = (round(spatial.weighted_score((d, t, b, v, pop)), 8) for pop in (a, m))
    # 旧的 A_capacity 和 A_deficit 没有足够证据，不能用树木比例代替。
    return dict(result, status='ok', HVI_intensity=rate, Risk_burden=amount, hvi_intensity=rate, risk_burden=amount,
                hvi_intensity_score=rate, risk_burden_score=amount, E_score=50 * (d + t), S_rate=100 * a,
                surface01=.5 * (b + v), amount01=m, pop_count_is_proxy=True,
                population_source='ASPECT_2020_65plus_band')


def compute_dual_axis_spatial_scores(
    cell_or_cells: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any] | list[dict[str, Any]]:
    """使用和整县制图相同的固定刻度。每格另需核验过的夜温和 65 岁以上人口量档。"""
    if cell_or_cells is None:
        return _score_single_spatial_cell(kwargs)
    if isinstance(cell_or_cells, Mapping):
        merged = dict(cell_or_cells)
        merged.update(kwargs)
        return _score_single_spatial_cell(merged)
    if isinstance(cell_or_cells, Sequence) and not isinstance(cell_or_cells, (str, bytes)):
        if kwargs:
            raise ValueError('不能把单格字段广播到整批网格')
        results: list[dict[str, Any]] = []
        for item in cell_or_cells:
            scored = _score_single_spatial_cell(item)
            # 单格计算不继承旧版的县域排名。
            row_out = dict(item, hvi_intensity_rank_county=None, risk_burden_rank_county=None)
            row_out.update(scored)
            results.append(row_out)
        return results
    raise TypeError('cell_or_cells 须为字典或字典序列')


def _average_ranks(values: Sequence[float]) -> list[float]:
    """计算带结平均秩（1..N），用于 Spearman 秩相关。"""
    n = len(values)
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and indexed[j][1] == indexed[i][1]:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)
        for k in range(i, j):
            ranks[indexed[k][0]] = avg_rank
        i = j
    return ranks


def _spearman_rank_correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    n = len(xs)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den_x = math.sqrt(sum((a - mx) ** 2 for a in rx))
    den_y = math.sqrt(sum((b - my) ** 2 for b in ry))
    if den_x <= 1e-12 or den_y <= 1e-12:
        return None
    return max(-1.0, min(1.0, num / (den_x * den_y)))


def _compare_rank_stability(
    base_vals: Sequence[float],
    perturbed_map: Mapping[str, Sequence[float]],
) -> tuple[dict[str, float], dict[str, float]]:
    spearman_by_excluded: dict[str, float] = {}
    max_shift_by_excluded: dict[str, float] = {}
    base_ranks = _average_ranks(base_vals)
    for key, pert in perturbed_map.items():
        pert_vals = [float(v) for v in pert]
        rho = _spearman_rank_correlation(base_vals, pert_vals)
        if rho is not None:
            spearman_by_excluded[str(key)] = round(rho, 6)
            pert_ranks = _average_ranks(pert_vals)
            max_shift_by_excluded[str(key)] = max(abs(a - b) for a, b in zip(base_ranks, pert_ranks))
    return spearman_by_excluded, max_shift_by_excluded


def leave_one_out_rank_stability(
    records: Sequence[Mapping[str, Any]] | None = None,
    indicator_keys: Sequence[str] | None = None,
    *,
    score_fn: Callable[[Sequence[Mapping[str, Any]], str | None], Sequence[float]] | None = None,
    weights: Mapping[str, float] | None = None,
    baseline_scores: Sequence[float] | None = None,
    perturbed_scores_by_key: Mapping[str, Sequence[float]] | None = None,
) -> dict[str, Any]:
    """在相同样本上计算留一指标的 Spearman 秩相关。缺测、零总权重或不等长时不补零。"""
    def incomplete(n, reason='unavailable'):
        return {'status': reason, 'n_items': n, 'spearman_by_excluded': {}}

    if baseline_scores is not None or perturbed_scores_by_key is not None:
        if baseline_scores is None or not perturbed_scores_by_key:
            return incomplete(0)
        base_vals = list(baseline_scores)
        n_items = len(base_vals)
        if n_items < 3:
            return incomplete(n_items, 'insufficient_items')
        perturbed_map = dict(perturbed_scores_by_key)
    else:
        rows = list(records) if records is not None else []
        n_items = len(rows)
        if n_items < 3:
            return incomplete(n_items, 'insufficient_items')
        keys = list(indicator_keys or ())
        if len(set(keys)) != len(keys) or len(keys) < 2:
            return incomplete(n_items, 'insufficient_indicators')
        if score_fn is not None:
            base_vals = list(score_fn(rows, None))
            perturbed_map = {key: list(score_fn(rows, key)) for key in keys}
        else:
            by_key = {k: _finite_float(weights.get(k) if weights is not None else 1.) for k in keys}
            if (any(v is None or v < 0 for v in by_key.values()) or sum(v > 0 for v in by_key.values()) < 2
                    or any(_finite_float(row.get(k)) is None for row in rows for k in keys)):
                return incomplete(n_items)

            def score(excluded):
                active = [k for k in keys if k != excluded]
                denominator = sum(by_key[k] for k in active)
                return [sum(by_key[k] * float(row[k]) for k in active) / denominator for row in rows]

            base_vals = score(None)
            perturbed_map = {key: score(key) for key in keys}

    if any(len(series) != n_items or any(_finite_float(value) is None for value in series)
           for series in [base_vals, *perturbed_map.values()]):
        return incomplete(n_items)
    spearman_by_excluded, max_shift_by_excluded = _compare_rank_stability(
        [float(v) for v in base_vals], perturbed_map
    )
    if len(spearman_by_excluded) != len(perturbed_map):
        return incomplete(n_items)

    rho_values = list(spearman_by_excluded.values())
    return {
        'status': 'ok',
        'n_items': n_items,
        'spearman_by_excluded': spearman_by_excluded,
        'min_spearman': min(rho_values),
        'mean_spearman': round(sum(rho_values) / len(rho_values), 6),
        'max_abs_rank_shift': max(max_shift_by_excluded.values()),
    }

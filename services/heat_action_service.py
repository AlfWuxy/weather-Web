# -*- coding: utf-8 -*-
"""当天室外天气与行动准备参考。分数不估计个人发病概率。"""
from __future__ import annotations

from core.heat_inputs import (
    current_temperature_label,
    daily_extremes,
    heat_notice,
    heat_ready,
    measurement,
    observed_temperature,
    outdoor_notices,
    trusted,
    verified_air,
    wind_speed_ms,
)
from core.normalization import (
    compute_layer1_weather_hazard,
    evaluate_fan_safety_quadrant,
    rothfusz_heat_index_c,
)
from core.time_utils import utcnow


class HeatActionService:
    """实况、日高低温、空气与连热分别核验。独立信号不因综合分缺测被抹掉。"""

    def calculate_heat_risk(self, weather_data, consecutive_hot_days=None, **kwargs):
        data = weather_data if isinstance(weather_data, dict) else {}
        now = utcnow()
        temp = observed_temperature(data, now)
        low, high = daily_extremes(data, now)
        humidity = measurement(data.get('humidity'), 0, 100) if temp is not None else None
        speed = wind_speed_ms(data) if temp is not None else None
        streak_days = self._parse_non_negative_int(consecutive_hot_days) if high is not None else None
        notice = heat_notice(data, now)
        outdoor = outdoor_notices(data, now)
        fan = evaluate_fan_safety_quadrant(
            temp, humidity, age=kwargs.get('age', data.get('age')),
            has_anticholinergic=kwargs.get('has_anticholinergic', data.get('has_anticholinergic', False)),
        )
        fan['relevant_for_heat'] = bool(notice or (temp is not None and temp >= 28.0))
        hi = rothfusz_heat_index_c(temp, humidity)
        cold_active = bool(outdoor.get('cold'))
        missing = [
            name for name, value in (
                ('temperature', temp), ('humidity', humidity), ('wind_speed', speed), ('temperature_min', low),
                ('temperature_max', high), ('consecutive_hot_days', streak_days),
            ) if value is None
        ]
        result = {
            'status': 'unavailable',
            'degraded': True,
            'missing_fields': missing,
            'wind_note': ('风速或单位未核实，不能计算无辐射体感和风寒。'
                          + ('热指数仅供阴凉、轻风条件参考。' if hi['domain_valid'] else '')) if speed is None else None,
            'night_min_status': 'missing' if low is None else 'ok',
            'streak_status': 'missing' if streak_days is None else 'minimum' if streak_days else 'not_reached',
            'risk_level': 'unavailable',
            'risk_score': None,
            'risk_score_norm': None,
            'heat_index': hi['heat_index_c'],
            'heat_index_domain_valid': hi['domain_valid'],
            'heat_index_reason': hi['reason'],
            'night_min': low,
            'forecast_high': high,
            'consecutive_hot_days': streak_days,
            'factor_scores': [],
            'fan_safety': fan,
            'cold_branch': {
                'active': cold_active,
                'season_mode': 'winter_cold' if cold_active else 'unavailable',
                'morning_peak_avoidance_window': None,
                'indoor_min_temp_c': None,
                'guidance_codes': ['CHECK_COLD_OUTDOORS'] if cold_active else [],
                'guidance_zh': outdoor.get('cold', ''),
            },
            'layer1_hazard': None,
            'heat_notice': notice,
            'outdoor_notices': outdoor,
            'mode': 'unavailable',
            'hazard_type': 'unavailable',
            'active_hazards': [],
            'air_quality_mode': 'unavailable_forecast' if data.get('is_forecast') else 'unavailable',
        }
        if not trusted(data):
            result['reason'] = ('mock_weather_rejected' if data.get('is_mock') or data.get('is_demo')
                                else 'unverified_weather')
            return result
        if temp is None:
            result['reason'] = 'forecast_only' if data.get('is_forecast') else 'missing_or_stale_observation'
            return result
        if not heat_ready(data, at=now):
            result.update(status='degraded', reason='incomplete_or_misaligned_weather')
            return result

        air_ok = verified_air(data)
        # 未经按日核验的历史数组不启用 EHF 或日际变异分量。研究入口可显式计算。
        layer1 = compute_layer1_weather_hazard(
            temp_c=temp, tmax_c=high, tmin_c=low, rh_pct=humidity,
            wind_ms=speed,
            aqi=data.get('aqi') if air_ok else None, pm25=data.get('pm25') if air_ok else None,
            air_quality_available=air_ok,
        )
        result.update(layer1_hazard=layer1, air_quality_mode=layer1['air_quality_mode'])
        if layer1['status'] != 'ok' or layer1['H_t'] is None:
            result['reason'] = layer1.get('reason') or 'layer1_unavailable'
            return result

        components = layer1['components']
        contributions = dict(layer1['contributions_before_cap'])
        hazard = layer1['H_t']
        streak_score = self._normalize_hot_days(streak_days)
        if streak_score is not None and streak_score > hazard and (layer1.get('ehf') or {}).get('status') != 'ok':
            hazard = 0.85 * hazard + 0.15 * streak_score
            contributions = {k: 0.85 * value for k, value in contributions.items()}
            contributions['hot_streak'] = 0.15 * streak_score

        active = []
        if notice or components['heat'] >= 0.45 or components.get('night', 0) >= 0.25 or 'hot_streak' in contributions:
            active.append('heat')
        if cold_active:
            active.append('cold')
        if components.get('air', 0.0) > 0.0 and (
            components['air'] >= 0.3 or components['air'] == max(components.values())
        ):
            active.append('air')
        if outdoor.get('wind'):
            active.append('wind')
        mode = 'mixed' if len(active) > 1 else active[0] if active else 'mild'
        if not cold_active:
            result['cold_branch']['season_mode'] = 'warm_heat' if 'heat' in active else 'mild'

        raw_score = hazard * 100.0
        score = round(raw_score, 1)
        level = self._risk_level_from_score(raw_score)
        result.update(
            status='ok' if not missing else 'degraded',
            degraded=bool(missing),
            risk_level=level,
            # 三档按原始分计算。页面不能用已取整的 35.0 再给 34.98 分升档。
            preview_levels={key: self._risk_level_from_score(raw_score, offset)
                            for key, offset in (('-0.1', -10), ('0', 0), ('0.1', 10))},
            rounding_note=(f'原分略低于 {score:g}，按原分分档。'
                           if self._risk_level_from_score(score) != level else None),
            risk_score=score,
            risk_score_norm=round(hazard, 3),
            thermal_mode=layer1['thermal_mode'],
            synergy_bonus=layer1['synergy_bonus'],
            mode=mode, hazard_type=mode, active_hazards=active,
            factor_scores=self._factor_scores(result, contributions, data),
        )
        return result

    @staticmethod
    def _factor_scores(result, contributions, data):
        """解释用封顶前各项分值，最高项、固定权重项及协同项与计算同源。"""
        layer1 = result['layer1_hazard']

        def degrees(val):
            return f'{val:.1f}°C' if val is not None else '缺测'

        current = current_temperature_label(data)
        labels = {
            'current_temperature': (f'{current}气温', degrees(measurement(data['temperature']))),
            'apparent_temperature': (f'{current}体感温度（无辐射）', degrees(layer1['apparent_temperature_c'])),
            'heat_index': (f'{current}热指数（阴凉处参考）', degrees(result['heat_index'])),
            'extreme_combination': ('极端温湿组合', '超出指数显示范围，请核对高温提示'),
            'forecast_high': ('今日预报最高温', degrees(result['forecast_high'])),
        }
        cold_label = {
            'current_temperature': f'{current}气温低',
            'forecast_low': '今日预报最低温',
            'wind_chill': f'{current}风寒体感',
        }
        descriptions = {
            'heat': labels[layer1['heat_source']],
            'cold': (cold_label.get(layer1['cold_source'], '低温参考'), degrees(layer1['cold_reference_c'])),
            'night': ('日最低温偏高（预报）', degrees(result['night_min'])),
            'hot_streak': ('连续高温记录', f"至少{result['consecutive_hot_days']}天"),
            'synergy': ('昼夜热叠加', '高温与较高日最低温同时出现'),
        }
        if 'air' in contributions:
            aqi, pm25 = measurement(data['aqi'], 0, 500), measurement(data['pm25'], 0, 1000)
            descriptions['air'] = ('空气质量实况', f'AQI {aqi:g}，PM2.5 {pm25:g} μg/m³')
        factors = []
        for key, contribution in contributions.items():
            if contribution <= 0:
                continue
            label, value = descriptions[key]
            factors.append({
                'key': key, 'label': label, 'value': value, 'contribution': contribution,
                'status': 'ok',
            })
        return sorted(factors, key=lambda item: item['contribution'], reverse=True)

    def build_risk_reasons(self, heat_result):
        """用最大余数法显示实际贡献占比。零分时不杜撰解释。"""
        if not isinstance(heat_result, dict) or not heat_result.get('risk_score'):
            return []
        factors = [f for f in (heat_result.get('factor_scores') or [])
                   if isinstance(f, dict) and measurement(f.get('contribution'), 0, 1)]
        total = sum(f['contribution'] for f in factors)
        if total <= 0:
            return []
        shares = [100 * f['contribution'] / total for f in factors]
        weights = [int(share) for share in shares]
        order = sorted(range(len(weights)), key=lambda i: shares[i] - weights[i], reverse=True)
        for i in order[:100 - sum(weights)]:
            weights[i] += 1
        return [
            {'label': f['label'], 'value': f['value'], 'weight': weight}
            for f, weight in zip(factors, weights) if weight
        ]

    @staticmethod
    def _heat_index_c(temp, humidity):
        return rothfusz_heat_index_c(temp, humidity)['heat_index_c']

    @staticmethod
    def _normalize_hot_days(days):
        return None if days is None else max(0.0, min((days - 1) / 4.0, 1.0))

    @staticmethod
    def _risk_level_from_score(score, offset=0):
        if score >= 75 + offset:
            return 'extreme'
        if score >= 55 + offset:
            return 'high'
        if score >= 35 + offset:
            return 'medium'
        return 'low'

    @staticmethod
    def _parse_non_negative_int(value):
        if type(value) is int and 0 <= value <= 366:
            return value
        return None

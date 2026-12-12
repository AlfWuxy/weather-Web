# -*- coding: utf-8 -*-
"""热环境规则。分数只用于比较防暑准备，不能推算个人发病概率。"""
import math

from core.heat_inputs import HeatWindow


def _value(raw, low, high):
    if type(raw) not in (float, int, str):
        return None
    try:
        value = float(raw)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and low <= value <= high else None


class HeatActionService:
    """Compute heat risk level from heat index, night min, and hot-day streak."""

    def calculate_heat_risk(self, weather_data, consecutive_hot_days=None):
        if isinstance(consecutive_hot_days, HeatWindow):
            window = consecutive_hot_days
            if (type(window.minimum) is not int or type(window.maximum) is not int
                    or not (0 <= window.minimum <= window.maximum <= 5)
                    or (window.minimum == 0 and window.maximum != 0)):
                raise ValueError('连续高温日期范围有误')
            low = self.calculate_heat_risk(weather_data, window.minimum)
            if window.minimum == window.maximum:
                return low
            high = self.calculate_heat_risk(weather_data, window.maximum)
            # 连热项单调，按两个端点检验即可囊括所有与现有资料相容的历史。
            level = low['risk_level'] if low['risk_level'] == high['risk_level'] else None
            return {
                **low, 'risk_score': None, 'risk_score_norm': None, 'risk_level': level,
                'consecutive_hot_days': None, 'factor_scores': [],
                'window': {
                    'min_days': window.minimum, 'max_days': window.maximum,
                    'min_score': low['risk_score'], 'max_score': high['risk_score'],
                    'min_level': low['risk_level'], 'max_level': high['risk_level'],
                }
            }
        temp = _value(weather_data.get('temperature'), -90, 65)
        humidity = _value(weather_data.get('humidity'), 0, 100)
        heat_index = self._heat_index_c(temp, humidity)
        night_min = _value(weather_data.get('temperature_min'), -90, 65)
        high = _value(weather_data.get('temperature_max'), -90, 65)
        if heat_index is None or high is None or night_min is None or night_min > high:
            raise ValueError('热环境资料不完整')
        streak_days = consecutive_hot_days
        if type(streak_days) is not int or not 0 <= streak_days <= 366:
            raise ValueError('连续天数无法核实')

        hi_score = self._normalize_heat_index(heat_index)
        night_score = self._normalize_night_temp(night_min)
        streak_score = self._normalize_hot_days(streak_days)

        factors = [
            {
                'key': 'heat_index',
                'label': '体感热',
                'value': self._format_temp_value(heat_index),
                'score': hi_score,
                'weight': 0.5
            },
            {
                'key': 'night_min',
                'label': '预报日最低温',
                'value': self._format_temp_value(night_min),
                'score': night_score,
                'weight': 0.3
            },
            {
                'key': 'hot_streak',
                'label': '连续高温天数',
                'value': '5天及以上' if streak_days >= 5 else f'{streak_days}天',
                'score': streak_score,
                'weight': 0.2
            }
        ]

        weighted_sum = sum(item['score'] * item['weight'] for item in factors)
        risk_score = round(max(0, min(weighted_sum * 100, 100)), 1)
        risk_level = self._risk_level_from_score(risk_score)

        return {
            'risk_level': risk_level,
            'risk_score': risk_score,
            'risk_score_norm': round(risk_score / 100.0, 3),
            'heat_index': heat_index,
            'night_min': night_min,
            'consecutive_hot_days': streak_days,
            'factor_scores': factors, 'window': None
        }

    def build_risk_reasons(self, heat_result):
        """Build normalized contributing factors for UI display."""
        factors = heat_result.get('factor_scores', []) if heat_result else []
        if not factors:
            return []

        weighted_values = [item['score'] * item['weight'] for item in factors]
        total = sum(weighted_values)
        if not math.isfinite(total) or total <= 0:
            return []
        weights = [max(0, round(value / total * 100)) for value in weighted_values]
        diff = 100 - sum(weights)
        if weights:
            max_idx = max(range(len(weights)), key=lambda i: weights[i])
            weights[max_idx] = max(0, weights[max_idx] + diff)

        normalized = []
        for item, weight in zip(factors, weights):
            normalized.append({
                'label': item['label'],
                'value': item['value'],
                'weight': weight
            })
        return normalized

    def _heat_index_c(self, temp, humidity):
        """按 WPC 分段法先在华氏度判定，再折回摄氏度。仅用于热环境项。"""
        c = _value(temp, -90, 65)
        r = _value(humidity, 0, 100)
        if c is None or r is None:
            return None
        t = 1.8 * c + 32
        simple = 0.5 * (t + 61 + (t - 68) * 1.2 + r * 0.094)
        hi = 0.5 * (simple + t)
        if hi >= 80:
            hi = (
                -42.379 + 2.04901523 * t + 10.14333127 * r - 0.22475541 * t * r
                - 0.00683783 * t * t - 0.05481717 * r * r + 0.00122874 * t * t * r
                + 0.00085282 * t * r * r - 0.00000199 * t * t * r * r
            )
            if r < 13 and 80 <= t <= 112:
                hi -= (13 - r) / 4 * math.sqrt((17 - abs(t - 95)) / 17)
            elif r > 85 and 80 <= t <= 87:
                hi += (r - 85) / 10 * (87 - t) / 5
        return round((hi - 32) / 1.8, 1)

    def _normalize_heat_index(self, heat_index):
        if heat_index is None:
            return 0
        return self._clamp((heat_index - 30) / 12, 0, 1)

    def _normalize_night_temp(self, night_min):
        if night_min is None:
            return 0
        return self._clamp((night_min - 24) / 6, 0, 1)

    def _normalize_hot_days(self, days):
        if days is None:
            return 0
        return self._clamp((days - 1) / 4, 0, 1)

    def _risk_level_from_score(self, score):
        if score >= 75:
            return 'extreme'
        if score >= 55:
            return 'high'
        if score >= 35:
            return 'medium'
        return 'low'

    @staticmethod
    def _format_temp_value(value):
        if value is None:
            return '--'
        return f'{value:.1f}°C'

    @staticmethod
    def _clamp(value, min_value, max_value):
        return max(min_value, min(value, max_value))

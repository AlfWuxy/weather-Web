# -*- coding: utf-8 -*-
"""
模块三：慢病风险预测服务（改进版）

功能：
D1. 病种专项RR调用（呼吸系统、心脑血管等）
D2. 去重后边际共病与闭合药码修正（严禁与 DLNM 内层重复计权）
D3. 建议生成（规则库 + 可审计触发条件 + 四象限电风扇安全规则 + 药物储运/禁停药红线）

公式：
DLNMRR = min(RawDLNMRR × DLNM Disease Modifier × DLNM Age Modifier, DLNM Cap)
PersonalRR = DLNMRR × ChronicAgeMarginal × ComorbidityMarginal × MedMarginal
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from core.normalization import (
    compute_layer3_vulnerability,
    evaluate_fan_safety_quadrant,
    external_goalpost_normalize,
)
from core.time_utils import utcnow
from core.weather import is_air_quality_available, is_air_quality_observation_fresh


_RISK_LEVEL_ORDER = {'低风险': 0, '中风险': 1, '高风险': 2}
_NO_SELF_STOP_NOTICE = '严禁自行停药或调整剂量，如需调整请携带药单联系医师或药师评估。'


class ChronicRiskService:
    """慢病风险预测服务"""

    def __init__(self):
        # 年龄放大系数（仅在 DLNM 未训练兜底分支且未内含 age_modifier 时使用）
        self.age_amplifiers = {
            (0, 18): {'name': '儿童青少年', 'general': 0.8, 'respiratory': 1.0, 'cardiovascular': 0.5},
            (18, 40): {'name': '青年', 'general': 0.9, 'respiratory': 0.9, 'cardiovascular': 0.7},
            (40, 60): {'name': '中年', 'general': 1.0, 'respiratory': 1.0, 'cardiovascular': 1.1},
            (60, 75): {'name': '老年', 'general': 1.3, 'respiratory': 1.4, 'cardiovascular': 1.5},
            (75, 85): {'name': '高龄', 'general': 1.5, 'respiratory': 1.6, 'cardiovascular': 1.8},
            (85, 120): {'name': '超高龄', 'general': 1.8, 'respiratory': 1.8, 'cardiovascular': 2.0},
        }

        # 共病放大系数与冷热/空气敏感词典（补齐肾病、糖尿病、脑卒中、慢阻肺及双向冷热敏）
        self.comorbidity_amplifiers = {
            '高血压': {
                'cardiovascular': 1.4,
                'general': 1.2,
                'domain': 'cardiovascular',
                'heat_sensitive': True,
                'cold_sensitive': True,
            },
            '糖尿病': {
                'cardiovascular': 1.3,
                'general': 1.2,
                'domain': 'cardiovascular',
                'heat_sensitive': True,
                'cold_sensitive': True,
            },
            '冠心病': {
                'cardiovascular': 1.6,
                'general': 1.3,
                'domain': 'cardiovascular',
                'cold_sensitive': True,
                'heat_sensitive': True,
            },
            'COPD': {
                'respiratory': 1.5,
                'general': 1.3,
                'domain': 'respiratory',
                'cold_sensitive': True,
                'heat_sensitive': True,
                'heat_threshold_c': 23.2,
                'aqi_sensitive': True,
            },
            '慢性阻塞性肺病': {
                'respiratory': 1.5,
                'general': 1.3,
                'domain': 'respiratory',
                'cold_sensitive': True,
                'heat_sensitive': True,
                'heat_threshold_c': 23.2,
                'aqi_sensitive': True,
            },
            '慢阻肺': {
                'respiratory': 1.5,
                'general': 1.3,
                'domain': 'respiratory',
                'cold_sensitive': True,
                'heat_sensitive': True,
                'heat_threshold_c': 23.2,
                'aqi_sensitive': True,
            },
            '哮喘': {
                'respiratory': 1.4,
                'general': 1.2,
                'domain': 'respiratory',
                'aqi_sensitive': True,
                'cold_sensitive': True,
                'heat_sensitive': True,
            },
            '慢性支气管炎': {
                'respiratory': 1.3,
                'general': 1.1,
                'domain': 'respiratory',
                'cold_sensitive': True,
                'heat_sensitive': True,
                'aqi_sensitive': True,
            },
            '心力衰竭': {
                'cardiovascular': 1.8,
                'general': 1.5,
                'domain': 'cardiovascular',
                'heat_sensitive': True,
                'cold_sensitive': True,
            },
            '脑卒中': {
                'cardiovascular': 1.5,
                'general': 1.3,
                'domain': 'cardiovascular',
                'cold_sensitive': True,
                'heat_sensitive': True,
            },
            '脑卒中史': {
                'cardiovascular': 1.5,
                'general': 1.3,
                'domain': 'cardiovascular',
                'cold_sensitive': True,
                'heat_sensitive': True,
            },
            '肾病': {
                'cardiovascular': 1.3,
                'general': 1.2,
                'domain': 'cardiovascular',
                'heat_sensitive': True,
                'cold_sensitive': True,
            },
            '关节炎': {
                'musculoskeletal': 1.4,
                'general': 1.1,
                'domain': 'musculoskeletal',
                'humidity_sensitive': True,
                'cold_sensitive': True,
            },
        }

        # 建议规则库（可审计、可版本化）
        self.recommendation_rules = self._init_recommendation_rules()

        # 规则库版本
        self.rules_version = '2.0.0'

    def _init_recommendation_rules(self):
        """初始化建议规则库"""
        return {
            # 高温相关规则
            'heat_high_rr': {
                'name': '高温出行准备',
                'trigger': lambda ctx: ctx.get('temperature') is not None and ctx['rr'] >= 1.3 and ctx['temperature'] >= 32,
                'priority': 'high',
                'category': '高温风险',
                'thresholds': {'temperature': '>=32', 'rr': '>=1.3'},
                'context_fields': ['temperature', 'rr'],
                'reason_template': '气温偏高（{temperature}°C）',
                'template': '气温 {temperature}°C。请核对出发和返程时段的天气，避开较热时段，安排阴凉处休息。有限液要求时按医嘱安排饮水。',
                'diseases': ['cardiovascular', 'general'],
            },
            'copd_heat_threshold': {
                'name': '慢阻肺日常准备',
                'trigger': lambda ctx: bool(ctx.get('has_copd')) and ctx.get('temperature') is not None and ctx['temperature'] > 23.2,
                'priority': 'high',
                'category': '呼吸照护',
                'thresholds': {'temperature': '>23.2', 'disease': 'COPD/慢阻肺'},
                'context_fields': ['temperature'],
                'reason_template': '关注慢阻肺，核对外出条件（{temperature}°C）',
                'template': '气温 {temperature}°C。请核对外出时的天气和空气质量，确认随身药品的保存要求。' + _NO_SELF_STOP_NOTICE,
                'diseases': ['respiratory'],
            },
            'heat_night': {
                'name': '热夜预警',
                'trigger': lambda ctx: ctx.get('hot_night', False),
                'priority': 'high',
                'category': '热夜预警',
                'thresholds': {'hot_night': True, 'hot_night_temp': '>=22'},
                'context_fields': ['hot_night_temp'],
                'reason_template': '预计夜间最低温度为 {hot_night_temp}°C',
                'template': '预计夜间最低温度为 {hot_night_temp}°C。{hot_night_cooling_guidance}',
                'diseases': ['cardiovascular'],
            },
            'heat_wave': {
                'name': '热浪预警',
                'trigger': lambda ctx: ctx.get('heat_wave_days', 0) >= 3,
                'priority': 'urgent',
                'category': '热浪预警',
                'thresholds': {'heat_wave_days': '>=3'},
                'context_fields': ['heat_wave_days'],
                'reason_template': '连续高温 {heat_wave_days} 天',
                'template': '连续 {heat_wave_days} 天高温。请安排阴凉处休息，和家人约好联系时间，如有不适及时就医。',
                'diseases': ['cardiovascular', 'general'],
            },

            # 低温相关规则
            'cold_high_rr': {
                'name': '低温出行准备',
                'trigger': lambda ctx: ctx.get('temperature') is not None and ctx['rr'] >= 1.2 and ctx['temperature'] <= 5,
                'priority': 'high',
                'category': '低温风险',
                'thresholds': {'temperature': '<=5', 'rr': '>=1.2'},
                'context_fields': ['temperature', 'rr'],
                'reason_template': '气温偏低（{temperature}°C）',
                'template': '气温 {temperature}°C。请准备保暖衣物，出门前核对沿途天气、路况和接送安排。',
                'diseases': ['respiratory', 'cardiovascular'],
            },
            'cold_wave': {
                'name': '寒潮预警',
                'trigger': lambda ctx: ctx.get('cold_wave_days', 0) >= 3,
                'priority': 'urgent',
                'category': '寒潮预警',
                'thresholds': {'cold_wave_days': '>=3'},
                'context_fields': ['cold_wave_days'],
                'reason_template': '连续低温 {cold_wave_days} 天',
                'template': '连续 {cold_wave_days} 天低温。请核对室内温度，提前安排保暖和接送。',
                'diseases': ['respiratory', 'cardiovascular'],
            },

            # 空气质量相关（仅实况可用且非 None 时触发）
            'aqi_high': {
                'name': '空气质量较差',
                'trigger': lambda ctx: bool(ctx.get('air_quality_available')) and ctx.get('aqi') is not None and ctx['aqi'] >= 150,
                'priority': 'high',
                'category': '空气质量',
                'thresholds': {'aqi': '>=150'},
                'context_fields': ['aqi'],
                'reason_template': '空气质量较差（AQI {aqi}）',
                'template': '空气质量指数为 {aqi}。请查看当地空气质量提示，核对是否有必要外出。',
                'diseases': ['respiratory'],
            },
            'aqi_moderate': {
                'name': '空气质量一般',
                'trigger': lambda ctx: bool(ctx.get('air_quality_available')) and ctx.get('aqi') is not None and 100 <= ctx['aqi'] < 150,
                'priority': 'medium',
                'category': '空气质量',
                'thresholds': {'aqi': '100-149'},
                'context_fields': ['aqi'],
                'reason_template': '空气质量指数 {aqi}',
                'template': '空气质量指数为 {aqi}。请核对当地提示，考虑缩短户外活动时间。',
                'diseases': ['respiratory'],
            },

            # 慢病管理
            'elderly_extreme_weather': {
                'name': '老年极端天气',
                'trigger': lambda ctx: ctx.get('temperature') is not None and ctx['age'] >= 65 and (ctx['temperature'] <= 5 or ctx['temperature'] >= 32),
                'priority': 'high',
                'category': '老年健康',
                'thresholds': {'age': '>=65', 'temperature': '<=5 or >=32'},
                'context_fields': ['age', 'temperature'],
                'reason_template': '核对冷热天气下的照护安排',
                'template': '外出前可与家人约好联系时间。如有用药安排，请核对药单。' + _NO_SELF_STOP_NOTICE,
                'diseases': ['general'],
            },
            'comorbidity_risk': {
                'name': '多病共存',
                'trigger': lambda ctx: len(ctx.get('chronic_diseases', [])) >= 2 and ctx['rr'] >= 1.2,
                'priority': 'high',
                'category': '多病共存',
                'thresholds': {'disease_count': '>=2', 'rr': '>=1.2'},
                'context_fields': ['disease_count', 'rr'],
                'reason_template': '填写了多项慢病',
                'template': '已填写多项慢病。如有不同的照护要求，请与医生或药师一起核对。' + _NO_SELF_STOP_NOTICE,
                'diseases': ['general'],
            },

            # 服药提醒
            'medication_reminder': {
                'name': '规律用药提醒',
                'trigger': lambda ctx: ctx.get('has_chronic_disease', False) or ctx.get('has_active_medications', False),
                'priority': 'low',
                'category': '用药提醒',
                'thresholds': {'has_chronic_disease': True},
                'context_fields': ['disease_count'],
                'reason_template': '慢病及长期用药需规律管理',
                'template': '请按医嘱规律服药，' + _NO_SELF_STOP_NOTICE,
                'diseases': ['general'],
            },
        }

    def get_age_amplifier(self, age, disease_type='general'):
        """获取年龄放大系数（供未训练兜底分支与对照审计使用）。"""
        for (age_min, age_max), amplifiers in self.age_amplifiers.items():
            if age_min <= age < age_max:
                return amplifiers.get(disease_type, amplifiers['general'])
        return 1.0

    def _match_comorbidity_entries(self, chronic_diseases):
        """把慢病列表去重映射到 comorbidity_amplifiers 词典条目。"""
        if not chronic_diseases:
            return []
        if isinstance(chronic_diseases, str):
            chronic_diseases = [chronic_diseases]

        matched = []
        seen_keys = set()
        for raw in chronic_diseases:
            disease = str(raw or '').strip()
            if not disease:
                continue
            for key, info in self.comorbidity_amplifiers.items():
                if key in disease or disease in key:
                    canonical_key = (
                        '慢阻肺'
                        if key in ('COPD', '慢性阻塞性肺病', '慢阻肺')
                        else ('脑卒中' if key in ('脑卒中', '脑卒中史') else key)
                    )
                    if canonical_key not in seen_keys:
                        seen_keys.add(canonical_key)
                        matched.append((canonical_key, info))
                    break
        return matched

    def get_comorbidity_amplifier(self, chronic_diseases, disease_type='general'):
        """保留兼容方法：计算传统共病系数（不应用于已包含病种曲线的主病种重复乘算）。"""
        matched = self._match_comorbidity_entries(chronic_diseases)
        if not matched:
            return 1.0

        max_amplifier = 1.0
        additional_factor = 0.0
        for _key, amplifiers in matched:
            amp = amplifiers.get(disease_type, amplifiers.get('general', 1.0))
            if amp > max_amplifier:
                additional_factor += (max_amplifier - 1.0) * 0.3 if max_amplifier > 1.0 else 0.0
                max_amplifier = amp
            else:
                additional_factor += (amp - 1.0) * 0.3
        return max_amplifier + additional_factor

    def get_marginal_comorbidity_amplifier(
        self,
        chronic_diseases,
        disease_type='general',
        *,
        dlnm_handled_disease=False,
    ):
        """仅计算超出 DLNM 主曲线的多重共病边际修正，杜绝同病种双层放大。"""
        matched = self._match_comorbidity_entries(chronic_diseases)
        if not matched:
            return 1.0

        if dlnm_handled_disease:
            same_domain = [item for item in matched if item[1].get('domain') == disease_type]
            if same_domain:
                excess_count = max(0, len(matched) - 1)
            else:
                excess_count = len(matched)
            return round(min(1.25, 1.0 + 0.08 * excess_count), 4)

        return round(min(1.30, 1.0 + 0.12 + 0.08 * max(0, len(matched) - 1)), 4)

    def _parse_vital_number(self, value, lower, upper):
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(parsed) or parsed < lower or parsed > upper:
            return None
        return parsed

    def _analyze_submitted_vitals(self, user_info):
        """旧规则的探索性调整只供内部对照。自测值不能据此分级或判断慢病控制。"""
        vitals = user_info.get('vitals') if isinstance(user_info.get('vitals'), dict) else {}
        sbp = self._parse_vital_number(user_info.get('sbp', vitals.get('sbp')), 60, 260)
        fbg = self._parse_vital_number(user_info.get('fbg', vitals.get('fbg')), 2.0, 30.0)

        score_adjustment = 0.0
        factors = []
        recommendations = []

        if sbp is not None:
            if sbp >= 180:
                score_adjustment += 14
                factors.append(f'近7天最高收缩压{sbp:g}mmHg。')
                recommendations.append('请尽快携带血压记录和药单联系医生复核。' + _NO_SELF_STOP_NOTICE)
            elif sbp >= 160:
                score_adjustment += 10
                factors.append(f'近7天最高收缩压{sbp:g}mmHg')
                recommendations.append('请带上血压记录和药单联系医生核对。' + _NO_SELF_STOP_NOTICE)
            elif sbp >= 140:
                score_adjustment += 6
                factors.append(f'近7天最高收缩压{sbp:g}mmHg')

        if fbg is not None:
            if fbg >= 11.1:
                score_adjustment += 12
                factors.append(f'近7天空腹血糖{fbg:g}mmol/L')
                recommendations.append('请尽快联系医生核对血糖记录和药单。' + _NO_SELF_STOP_NOTICE)
            elif fbg >= 7.0:
                score_adjustment += 8
                factors.append(f'近7天空腹血糖{fbg:g}mmol/L')
                recommendations.append('请记录空腹血糖变化，按医嘱复诊。' + _NO_SELF_STOP_NOTICE)
            elif fbg >= 6.1:
                score_adjustment += 4
                factors.append(f'近7天空腹血糖{fbg:g}mmol/L')

        return {
            'sbp': sbp,
            'fbg': fbg,
            'score_adjustment': min(score_adjustment, 18.0),
            'factors': factors,
            'recommendations': recommendations,
        }

    def _get_score_risk_level(self, score):
        if score >= 70:
            return '高风险'
        if score >= 40:
            return '中风险'
        return '低风险'

    @staticmethod
    def _max_risk_level(level_a, level_b):
        """单调取更高风险等级，防止体征叠加后风险等级反降。"""
        return level_a if _RISK_LEVEL_ORDER.get(level_a, 0) >= _RISK_LEVEL_ORDER.get(level_b, 0) else level_b

    @staticmethod
    def _parse_night_temperature(weather_data):
        """老接口允许专门传夜温。全日、滚动小时极值与未经核对的估计不代表今晚。"""
        if not isinstance(weather_data, dict):
            return None
        if (weather_data.get('temperature_range_source') not in (None, 'night')
                or weather_data.get('temperature_estimated')):
            return None
        for key in ('temperature_min', 'tmin'):
            if key not in weather_data:
                continue
            raw = weather_data.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and -90 <= value <= 60:
                return value
        return None

    @staticmethod
    def _parse_optional_float(weather_data, field, lower, upper):
        if not isinstance(weather_data, dict):
            return None
        raw = weather_data.get(field)
        if raw is None or isinstance(raw, bool):
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value) or not (lower <= value <= upper):
            return None
        return value

    def _resolve_air_quality(self, weather_data):
        """解析空气质量输入，缺失/预报/Mock 时剔除空气维度而不填 50。"""
        if not isinstance(weather_data, dict):
            return None, False, 'unavailable'
        if weather_data.get('is_forecast'):
            return None, False, 'unavailable_forecast'
        if weather_data.get('is_mock') or weather_data.get('is_demo'):
            return None, False, 'unavailable_mock'
        if not is_air_quality_observation_fresh(weather_data):
            return None, False, 'unavailable_stale'
        if not is_air_quality_available(weather_data):
            return None, False, 'unavailable'

        aqi_val = self._parse_optional_float(weather_data, 'aqi', 0.0, 500.0)
        if aqi_val is None:
            return None, False, 'unavailable'
        return int(round(aqi_val)), True, 'observed'

    def _build_hot_night_cooling_guidance(self, fan_safety):
        """室外温湿度不能当成卧室测量，不按年龄或药物给出风扇安全承诺。"""
        if isinstance(fan_safety, dict) and fan_safety.get('guidance_zh'):
            return fan_safety['guidance_zh']
        return '请先核对卧室温湿度，暂不建议单凭电风扇降温。'

    def predict_individual_risk(self, user_info, weather_data, target_diseases=None):
        """
        预测个体慢病风险

        参数:
        - user_info: 用户信息 {age, gender, chronic_diseases, medication_class_codes, ...}
        - weather_data: 天气数据 {temperature, humidity, aqi, ...}
        - target_diseases: 目标疾病类型列表
        """
        from services.dlnm_risk_service import get_dlnm_service

        user_info = user_info if isinstance(user_info, dict) else {}
        weather_data = weather_data if isinstance(weather_data, dict) else {}

        # 不用典型年龄代替未填项，不截断小数或把布尔值当年龄。
        age = user_info.get('age')
        if type(age) is str and 1 <= len(age) <= 3 and age.isascii() and age.isdecimal():
            age = int(age)
        if type(age) is not int or not 1 <= age <= 150:
            age = None

        chronic_diseases = user_info.get('chronic_diseases', [])
        if isinstance(chronic_diseases, str):
            if chronic_diseases:
                try:
                    chronic_diseases = json.loads(chronic_diseases)
                except json.JSONDecodeError:
                    chronic_diseases = [chronic_diseases]
            else:
                chronic_diseases = []
        elif chronic_diseases is None:
            chronic_diseases = []
        if not isinstance(chronic_diseases, list):
            chronic_diseases = [str(chronic_diseases)] if chronic_diseases else []
        chronic_diseases = [str(d).strip() for d in chronic_diseases if str(d).strip()]

        medication_class_codes = user_info.get('medication_class_codes')
        if isinstance(medication_class_codes, str):
            try:
                medication_class_codes = json.loads(medication_class_codes)
            except json.JSONDecodeError:
                medication_class_codes = [medication_class_codes]

        temperature = self._parse_optional_float(weather_data, 'temperature', -90.0, 60.0)
        humidity = self._parse_optional_float(weather_data, 'humidity', 0.0, 100.0)
        night_temp = self._parse_night_temperature(weather_data)
        aqi_val, air_quality_available, air_quality_mode = self._resolve_air_quality(weather_data)
        is_mock = bool(weather_data.get('is_mock') or weather_data.get('is_demo'))

        h_heat = external_goalpost_normalize(temperature, 26.0, 39.0) if temperature is not None else None
        cold_ref = night_temp if night_temp is not None else temperature
        h_cold = external_goalpost_normalize(cold_ref, -6.5, 5.0, invert=True) if cold_ref is not None else None

        layer3_med = compute_layer3_vulnerability(
            v_phys=0.0,
            medication_class_codes=medication_class_codes,
            med_storage_env_code=user_info.get('med_storage_env_code'),
            med_supply_buffer_code=user_info.get('med_supply_buffer_code'),
            med_climate_review_code=user_info.get('med_climate_review_code'),
            season='auto',
            h_heat=h_heat,
            h_cold=h_cold,
            rh_pct=humidity,
        )
        med_marginal_modifier = (
            round(1.0 + min(0.25, 0.25 * float(layer3_med['v_med_physio'])), 4)
            if layer3_med['med_profile_status'] == 'assessed' and layer3_med['v_med_physio'] > 0
            else 1.0
        )

        def unavailable(reason):
            # 不把缺失模型、超出温度范围或无效天气误记为低档。独立清单保留。
            static_recs = [
                {
                    'rule_id': f"med_prep_{alert['code'].lower()}",
                    'category': '用药储运准备',
                    'priority': alert.get('level', 'medium'),
                    'advice': alert['message'],
                    'applicable_diseases': ['general'],
                }
                for alert in layer3_med.get('static_med_prep_alerts', [])
            ]
            if chronic_diseases or layer3_med['active_medication_codes']:
                static_recs.append({
                    'rule_id': 'check_medication_plan',
                    'category': '用药安排',
                    'priority': 'medium',
                    'advice': '如需取药，请核对余药、药房开放时间及接送安排。' + _NO_SELF_STOP_NOTICE,
                    'applicable_diseases': ['general'],
                })
            if temperature is not None and not is_mock and (temperature <= 5 or temperature >= 35):
                static_recs.insert(0, {
                    'rule_id': 'check_trip_weather',
                    'category': '出行安排',
                    'priority': 'high',
                    'advice': '请分别核对出发和回程的天气，与家人确认接送安排。',
                    'applicable_diseases': ['general'],
                })
            return {
                'status': 'unavailable',
                'reason': reason,
                'triple_whammy_detected': layer3_med['triple_whammy_detected'],
                'user_profile': {
                    'age': age,
                    'age_group': self._get_age_group_name(age),
                    'chronic_diseases': chronic_diseases,
                    'disease_count': len(chronic_diseases),
                    'medication_class_codes': layer3_med['active_medication_codes'],
                    'med_profile_status': layer3_med['med_profile_status'],
                    'vitals': {'sbp': None, 'fbg': None},
                },
                'weather': {
                    'temperature': temperature,
                    'aqi': aqi_val,
                    'humidity': humidity,
                    'air_quality_available': air_quality_available,
                    'air_quality_mode': air_quality_mode,
                },
                'disease_risks': {},
                'overall_risk': {
                    'rr': None,
                    'level': 'unavailable',
                    'color': 'secondary',
                    'score': None,
                },
                'recommendations': static_recs,
                'static_med_prep_alerts': layer3_med['static_med_prep_alerts'],
                'layer3_vulnerability': layer3_med,
                'vital_adjustment': self._analyze_submitted_vitals(user_info),
                'explain': {
                    'reasons': [],
                    'actions': [item['advice'] for item in static_recs],
                    'escalation': [],
                    'disclaimer': '当前资料不足以计算病种参考分。' + _NO_SELF_STOP_NOTICE,
                },
                'rule_version': self.rules_version,
                'triggered_rules': [],
                'alert': None,
                'air_quality_excluded': not air_quality_available,
            }

        if temperature is None or is_mock:
            return unavailable('mock_weather_rejected' if is_mock else 'missing_temperature')
        if age is None:
            return unavailable('age_unknown')

        try:
            dlnm = get_dlnm_service()
        except (ImportError, LookupError, ValueError, ArithmeticError, RuntimeError, TypeError, OSError):
            return unavailable('model_unavailable')

        if target_diseases is None:
            target_diseases = self._infer_disease_types(chronic_diseases)

        risks = {}
        max_risk = {'rr': 1.0, 'disease_type': 'general'}
        vital_adjustment = self._analyze_submitted_vitals(user_info)

        for disease_type in target_diseases:
            try:
                dlnm_adjusted_rr, dlnm_breakdown = dlnm.calculate_rr(
                    temperature,
                    disease_type=disease_type,
                    age=age,
                )
            except (AttributeError, LookupError, ValueError, ArithmeticError, RuntimeError, TypeError, OSError):
                return unavailable('model_unavailable')

            if not isinstance(dlnm_breakdown, dict):
                return unavailable('model_unavailable')
            if (not isinstance(dlnm_adjusted_rr, (int, float)) or isinstance(dlnm_adjusted_rr, bool)
                    or not 0 < dlnm_adjusted_rr < math.inf
                    or dlnm_breakdown.get('status', 'ok') != 'ok'
                    or dlnm_breakdown.get('calculation_branch') in ('unavailable', 'untrained_fallback')):
                reason = dlnm_breakdown.get('reason')
                return unavailable(reason if reason in (
                    'invalid_temperature', 'outside_profile_range', 'invalid_lag_series',
                ) else 'model_unavailable')
            raw_dlnm_rr = dlnm_breakdown.get('raw_dlnm_rr')
            dlnm_disease_modifier = dlnm_breakdown.get(
                'dlnm_disease_modifier', dlnm_breakdown.get('disease_modifier', 1.0)
            )
            dlnm_age_modifier = dlnm_breakdown.get(
                'dlnm_age_modifier', dlnm_breakdown.get('age_modifier', 1.0)
            )
            if any(type(value) not in (float, int) or not 0 < value < math.inf
                   for value in (raw_dlnm_rr, dlnm_disease_modifier, dlnm_age_modifier)):
                return unavailable('model_unavailable')
            uncapped = dlnm_breakdown.get(
                'uncapped_final_rr', raw_dlnm_rr * dlnm_disease_modifier * dlnm_age_modifier
            )
            if type(uncapped) not in (float, int) or not 0 < uncapped < math.inf:
                return unavailable('model_unavailable')
            dlnm_adjusted_rr = float(dlnm_adjusted_rr)
            calculation_branch = dlnm_breakdown.get('calculation_branch')
            if not calculation_branch:
                return unavailable('model_unavailable')
            scope = dlnm_breakdown.get('outcome_scope')
            if scope not in ('cases_60plus', 'cases_60plus_dedup', 'elderly_cases_legacy'):
                scope = 'unknown'

            dlnm_handled_age = (
                calculation_branch != 'untrained_fallback'
                and ('dlnm_age_modifier' in dlnm_breakdown or 'age_modifier' in dlnm_breakdown)
            )
            dlnm_handled_disease = (
                calculation_branch != 'untrained_fallback'
                and disease_type in ('cardiovascular', 'respiratory', 'digestive')
                and ('dlnm_disease_modifier' in dlnm_breakdown or 'disease_modifier' in dlnm_breakdown)
            )

            raw_age_amp = self.get_age_amplifier(age, disease_type)
            chronic_age_amp = 1.0 if dlnm_handled_age else raw_age_amp
            comorbidity_amp = self.get_marginal_comorbidity_amplifier(
                chronic_diseases,
                disease_type,
                dlnm_handled_disease=dlnm_handled_disease,
            )

            # 无重复计权公式：DLNM 已内含年龄与主病种曲线时不再外部乘算同一因子
            personal_rr = dlnm_adjusted_rr * chronic_age_amp * comorbidity_amp * med_marginal_modifier
            risk_score_before_vitals = min(100.0, round(personal_rr * 30.0, 1))
            pre_vital_level = self._max_risk_level(
                self._get_risk_level(personal_rr),
                self._get_score_risk_level(risk_score_before_vitals),
            )

            risks[disease_type] = {
                'base_rr': round(dlnm_adjusted_rr, 3),
                'raw_dlnm_rr': round(raw_dlnm_rr, 4),
                'dlnm_disease_modifier': round(dlnm_disease_modifier, 4),
                'dlnm_age_modifier': round(dlnm_age_modifier, 4),
                'dlnm_uncapped_rr': round(uncapped, 4),
                'outcome_scope': scope,
                'is_cases_60plus_aligned': (
                    scope in ('cases_60plus', 'cases_60plus_dedup')
                    and dlnm_breakdown.get('is_cases_60plus_aligned') is True
                ),
                'dlnm_adjusted_rr': round(dlnm_adjusted_rr, 4),
                'dlnm_rr_cap': dlnm_breakdown.get('rr_cap'),
                'dlnm_rr_cap_applied': bool(dlnm_breakdown.get('rr_cap_applied')),
                'dlnm_calculation_branch': calculation_branch,
                'age_amplifier': round(chronic_age_amp, 2),
                'chronic_age_amplifier': round(chronic_age_amp, 2),
                'legacy_age_amplifier': round(raw_age_amp, 2),
                'comorbidity_amplifier': round(comorbidity_amp, 2),
                'med_marginal_modifier': round(med_marginal_modifier, 4),
                'double_counting_prevented': True,
                'personal_rr': round(personal_rr, 3),
                'risk_level': pre_vital_level,
                'risk_score_before_vitals': risk_score_before_vitals,
                'risk_score': risk_score_before_vitals,
            }

            if vital_adjustment['score_adjustment']:
                relevance = 1.0 if disease_type in ('cardiovascular', 'general') else 0.4
                adjusted_score = min(
                    100.0,
                    risks[disease_type]['risk_score'] + vital_adjustment['score_adjustment'] * relevance,
                )
                risks[disease_type]['risk_score'] = round(adjusted_score, 1)
                risks[disease_type]['vital_adjustment'] = round(vital_adjustment['score_adjustment'] * relevance, 1)
                risks[disease_type]['vital_relevance'] = relevance
                # 单调升级/维持：体征提交绝不可将原高风险降级为中风险
                risks[disease_type]['risk_level'] = self._max_risk_level(
                    pre_vital_level,
                    self._get_score_risk_level(adjusted_score),
                )

            if personal_rr > max_risk['rr']:
                max_risk = {'rr': personal_rr, 'disease_type': disease_type}

        if not risks:
            return unavailable('model_unavailable')

        fan_safety = evaluate_fan_safety_quadrant(
            temperature,
            humidity,
            age=age,
            has_anticholinergic=layer3_med['has_anticholinergic'],
        )
        hot_night_cooling_guidance = self._build_hot_night_cooling_guidance(fan_safety)
        matched_comorbidities = self._match_comorbidity_entries(chronic_diseases)
        has_copd = any(key == '慢阻肺' for key, _ in matched_comorbidities)
        has_aqi_sensitive = any(info.get('aqi_sensitive') for _, info in matched_comorbidities)

        context = {
            'age': age,
            'temperature': temperature,
            'rr': max_risk['rr'],
            'disease_type': max_risk['disease_type'],
            'chronic_diseases': chronic_diseases,
            'has_chronic_disease': len(chronic_diseases) > 0,
            'has_active_medications': layer3_med['med_profile_status'] == 'assessed',
            'has_copd': has_copd,
            'has_aqi_sensitive_disease': has_aqi_sensitive,
            'disease_count': len(chronic_diseases),
            'aqi': aqi_val,
            'air_quality_available': air_quality_available,
            'air_quality_mode': air_quality_mode,
            'hot_night': night_temp is not None and night_temp >= 22.0,
            'hot_night_temp': night_temp,
            'hot_night_cooling_guidance': hot_night_cooling_guidance,
            'heat_wave_days': weather_data.get('heat_wave_days', 0),
            'cold_wave_days': weather_data.get('cold_wave_days', 0),
        }

        recommendations = self._generate_recommendations(context, risks)
        existing_advice = {
            item.get('advice')
            for item in recommendations
            if isinstance(item, dict)
        }

        # 接入闭合药码、Triple Whammy 及独立静态储运/余药提示
        if layer3_med['triple_whammy_detected']:
            tw_advice = (
                '已勾选非甾体抗炎药、利尿剂和 ACEI 或 ARB 类降压药。'
                '请和医生或药师确认是否同时使用以及需要注意什么。' + _NO_SELF_STOP_NOTICE
            )
            if tw_advice not in existing_advice:
                recommendations.append({
                    'rule_id': 'med_triple_whammy',
                    'category': '多重用药关注',
                    'priority': 'high',
                    'advice': tw_advice,
                    'applicable_diseases': ['cardiovascular', 'general'],
                })
                existing_advice.add(tw_advice)

        for alert in layer3_med.get('static_med_prep_alerts', []):
            if alert['code'] == 'MED_COMBINATION_REVIEW' and layer3_med['triple_whammy_detected']:
                continue
            msg = alert['message']
            if msg not in existing_advice:
                recommendations.append({
                    'rule_id': f"med_prep_{alert['code'].lower()}",
                    'category': '用药储运准备',
                    'priority': alert.get('level', 'medium'),
                    'advice': msg,
                    'applicable_diseases': ['general'],
                })
                existing_advice.add(msg)

        if vital_adjustment['recommendations']:
            for advice in vital_adjustment['recommendations']:
                if advice in existing_advice:
                    continue
                recommendations.append({
                    'rule_id': 'submitted_vitals',
                    'category': '自测指标',
                    'priority': 'medium',
                    'advice': advice,
                    'applicable_diseases': ['cardiovascular', 'general'],
                })
                existing_advice.add(advice)

        explain, triggered_rules = self.build_explain(context, recommendations)
        if layer3_med['triple_whammy_detected']:
            triggered_rules.append({
                'rule_id': 'med_triple_whammy',
                'name': '三类选项待核对',
                'thresholds': {'medication_classes': 'MED_NSAID + MED_DIURETIC + MED_RAAS'},
                'params': {'selection': 'three_classes_selected'},
                'triggered_at': utcnow().isoformat(),
            })

        overall_rr = max(r['personal_rr'] for r in risks.values())
        overall_score = max(r['risk_score'] for r in risks.values())
        highest_disease_level = max(
            (r['risk_level'] for r in risks.values()),
            key=lambda lv: _RISK_LEVEL_ORDER.get(lv, 0),
            default='低风险',
        )
        overall_level = self._max_risk_level(highest_disease_level, self._get_score_risk_level(overall_score))

        return {
            'status': 'ok',
            'score_role': 'exploratory_chronic_reference',
            'user_profile': {
                'age': age,
                'age_group': self._get_age_group_name(age),
                'chronic_diseases': chronic_diseases,
                'disease_count': len(chronic_diseases),
                'medication_class_codes': layer3_med['active_medication_codes'],
                'med_profile_status': layer3_med['med_profile_status'],
                'vitals': {
                    'sbp': vital_adjustment['sbp'],
                    'fbg': vital_adjustment['fbg'],
                },
            },
            'weather': {
                'temperature': temperature,
                'aqi': aqi_val,
                'humidity': humidity,
                'air_quality_available': air_quality_available,
                'air_quality_mode': air_quality_mode,
            },
            'air_quality_excluded': not air_quality_available,
            'disease_risks': risks,
            'overall_risk': {
                'rr': round(overall_rr, 3),
                'level': overall_level,
                'color': 'danger' if overall_level == '高风险' else 'warning' if overall_level == '中风险' else 'success',
                'score': min(100, round(overall_score, 1)),
            },
            'recommendations': recommendations,
            'static_med_prep_alerts': layer3_med['static_med_prep_alerts'],
            'triple_whammy_detected': layer3_med['triple_whammy_detected'],
            'has_anticholinergic': layer3_med['has_anticholinergic'],
            'med_marginal_modifier': med_marginal_modifier,
            'layer3_vulnerability': layer3_med,
            'fan_safety': fan_safety,
            'vital_adjustment': vital_adjustment,
            'explain': explain,
            'rule_version': self.rules_version,
            'triggered_rules': triggered_rules,
            'alert': overall_level == '高风险',
        }

    def _infer_disease_types(self, chronic_diseases):
        """根据慢性病推断相关疾病类型（补齐肾病/糖尿病/脑卒中/慢阻肺词典对齐）。"""
        types = {'general'}

        for disease in chronic_diseases:
            disease_lower = disease.lower() if isinstance(disease, str) else ''

            if any(kw in disease_lower for kw in ['心', '血压', '冠心', '心力', '心脏', '卒中', '中风', '糖尿', '血糖', '肾']):
                types.add('cardiovascular')

            if any(kw in disease_lower for kw in ['呼吸', '肺', '支气管', '哮喘', 'copd', '慢阻肺']):
                types.add('respiratory')

            if any(kw in disease_lower for kw in ['消化', '胃', '肠']):
                types.add('digestive')

        return list(types)

    def _get_risk_level(self, rr):
        """根据RR确定风险等级"""
        if rr >= 1.5:
            return '高风险'
        if rr >= 1.2:
            return '中风险'
        return '低风险'

    def _get_age_group_name(self, age):
        """获取年龄段名称"""
        if age is None:
            return '未知'
        for (age_min, age_max), info in self.age_amplifiers.items():
            if age_min <= age < age_max:
                return info['name']
        return '未知'

    def _build_safe_context(self, context):
        """构建安全上下文（移除 silent aqi=50 默认）。"""
        raw_aqi = context.get('aqi')
        aqi_clean = None
        if raw_aqi is not None and not isinstance(raw_aqi, bool):
            try:
                parsed_aqi = float(raw_aqi)
                if math.isfinite(parsed_aqi) and 0.0 <= parsed_aqi <= 500.0:
                    aqi_clean = int(round(parsed_aqi))
            except (TypeError, ValueError):
                aqi_clean = None

        aq_available = bool(context.get('air_quality_available', aqi_clean is not None)) and (aqi_clean is not None)
        return {
            'age': context.get('age', 50),
            'temperature': context.get('temperature'),
            'rr': context.get('rr', 1.0),
            'disease_type': context.get('disease_type', 'general'),
            'chronic_diseases': context.get('chronic_diseases', []),
            'has_chronic_disease': context.get('has_chronic_disease', False),
            'has_active_medications': context.get('has_active_medications', False),
            'has_copd': context.get('has_copd', False),
            'has_aqi_sensitive_disease': context.get('has_aqi_sensitive_disease', False),
            'disease_count': context.get('disease_count', 0),
            'aqi': aqi_clean if aq_available else None,
            'air_quality_available': aq_available,
            'air_quality_mode': context.get('air_quality_mode', 'observed' if aq_available else 'unavailable'),
            'hot_night': context.get('hot_night', False),
            'hot_night_temp': context.get('hot_night_temp'),
            'hot_night_cooling_guidance': context.get(
                'hot_night_cooling_guidance',
                '建议优先使用空调或遮阳通风保持卧室凉爽（当前缺少湿度实况，暂不建议单凭电风扇降温）。',
            ),
            'heat_wave_days': context.get('heat_wave_days', 0),
            'cold_wave_days': context.get('cold_wave_days', 0),
        }

    def _format_rule_text(self, template_str, safe_context):
        """显式具名格式化模板，避免使用高风险动态 **kwargs 解包。"""
        return template_str.format(
            age=safe_context.get('age'),
            temperature=safe_context.get('temperature'),
            rr=safe_context.get('rr', 1.0),
            disease_type=safe_context.get('disease_type', 'general'),
            disease_count=safe_context.get('disease_count', 0),
            aqi=safe_context.get('aqi'),
            hot_night_temp=safe_context.get('hot_night_temp'),
            hot_night_cooling_guidance=safe_context.get('hot_night_cooling_guidance', ''),
            heat_wave_days=safe_context.get('heat_wave_days', 0),
            cold_wave_days=safe_context.get('cold_wave_days', 0),
        )

    def _evaluate_triggered_rules(self, context):
        """评估触发规则"""
        triggered_rules = []
        safe_context = self._build_safe_context(context)

        for rule_id, rule in self.recommendation_rules.items():
            try:
                trigger_func = rule.get('trigger')
                if callable(trigger_func) and trigger_func(safe_context):
                    triggered_rules.append((rule_id, rule))
            except Exception:
                continue

        return triggered_rules, safe_context

    def _generate_recommendations(self, context, risks):
        """生成个性化建议"""
        del risks
        recommendations = []
        triggered_rules, safe_context = self._evaluate_triggered_rules(context)

        priority_order = {'urgent': 0, 'high': 1, 'medium': 2, 'low': 3}
        triggered_rules.sort(key=lambda x: priority_order.get(x[1].get('priority', 'low'), 99))

        seen_categories = set()
        for rule_id, rule in triggered_rules:
            category = rule.get('category', '健康建议')
            if category in seen_categories:
                continue

            seen_categories.add(category)

            try:
                advice_text = self._format_rule_text(rule.get('template', ''), safe_context)
            except (KeyError, ValueError, TypeError):
                advice_text = rule.get('template', '请注意健康')

            recommendations.append({
                'rule_id': rule_id,
                'category': category,
                'priority': rule.get('priority', 'low'),
                'advice': advice_text,
                'applicable_diseases': rule.get('diseases', ['general']),
            })

        if not recommendations:
            recommendations.append({
                'rule_id': 'default',
                'category': '日常健康',
                'priority': 'low',
                'advice': '保持规律作息与均衡饮食，定期核查常备药储运与余药；' + _NO_SELF_STOP_NOTICE,
                'applicable_diseases': ['general'],
            })

        return recommendations

    def build_explain(self, context, actions_source=None):
        """生成可解释输出"""
        triggered_rules, safe_context = self._evaluate_triggered_rules(context)
        triggered_rules.sort(key=lambda x: {'urgent': 0, 'high': 1, 'medium': 2, 'low': 3}.get(x[1].get('priority', 'low'), 99))

        triggered_output = []
        reasons = []
        now_str = utcnow().isoformat()
        for rule_id, rule in triggered_rules:
            reason_template = rule.get('reason_template')
            if reason_template:
                try:
                    reason_text = self._format_rule_text(reason_template, safe_context)
                except Exception:
                    reason_text = reason_template
                if reason_text not in reasons and len(reasons) < 3:
                    reasons.append(reason_text)
            params = {}
            for key in rule.get('context_fields', []):
                params[key] = safe_context.get(key)
            triggered_output.append({
                'rule_id': rule_id,
                'name': rule.get('name', rule.get('category', rule_id)),
                'thresholds': rule.get('thresholds', {}),
                'params': params,
                'triggered_at': now_str,
            })

        actions = []
        if actions_source:
            for item in actions_source:
                advice = item.get('advice') if isinstance(item, dict) else None
                if advice and advice not in actions:
                    actions.append(advice)
                if len(actions) >= 5:
                    break
        if not actions:
            actions = [
                '注意合理补水（限液慢病遵医嘱），避开高热或清晨寒峰时段外出。',
                '按时服药，规律作息；' + _NO_SELF_STOP_NOTICE,
                '如有不适，请及时寻求医疗帮助。',
            ]

        escalation = []
        if safe_context.get('rr', 1.0) >= 1.5 or safe_context.get('heat_wave_days', 0) >= 3 or safe_context.get('cold_wave_days', 0) >= 3:
            escalation.append('如出现胸痛、呼吸困难、意识模糊、高热无汗或少尿/无尿等，请立即就医或拨打120。')
        if safe_context.get('age', 0) >= 75 or safe_context.get('disease_count', 0) >= 2:
            escalation.append('建议及时联系家属或村医协助观察。')
        aqi_val = safe_context.get('aqi')
        if safe_context.get('air_quality_available') and aqi_val is not None and aqi_val >= 200:
            escalation.append('若持续咳喘或胸闷，请联系医生评估。')

        return {
            'reasons': reasons[:3],
            'actions': actions[:5],
            'escalation': escalation[:3],
            'air_quality_mode': safe_context.get('air_quality_mode'),
            'disclaimer': '探索性参考分不能判断个人病情。有不适请及时就医。' + _NO_SELF_STOP_NOTICE,
        }, triggered_output

    def predict_population_risk(self, population_info, weather_data):
        """只查群体温度情景。没有各分层的拟合曲线和分母，不构造代表患者或排名。"""
        from core.heat_inputs import measurement
        from services.chronic_guidance import aligned_reference
        from services.dlnm_risk_service import get_dlnm_service

        del population_info
        data = weather_data if isinstance(weather_data, dict) else {}
        temperature = measurement(data.get('temperature'))
        if (any(data.get(k, False) is not False for k in ('is_mock', 'is_demo', 'is_forecast', 'is_stale'))
                or data.get('temperature_unit', '°C') != '°C'):
            temperature = None
        aqi, air_available, mode = self._resolve_air_quality(data)
        result = {
            'status': 'unavailable', 'reason': 'model_unavailable', 'individual_adjustment': False,
            'population_reference': None, 'stratified_risks': {}, 'high_risk_groups': [],
            'weather': {
                'temperature': temperature, 'aqi': aqi, 'air_quality_available': air_available,
                'air_quality_mode': mode,
            },
            'overall_summary': {'highest_risk_group': None, 'highest_rr': None, 'high_risk_count': None},
        }
        if temperature is None:
            return {**result, 'reason': 'missing_or_invalid_weather'}

        try:
            value, metadata = get_dlnm_service().calculate_rr(temperature)
        except (AttributeError, ImportError, LookupError, ValueError, ArithmeticError, RuntimeError, TypeError, OSError):
            return result
        if not isinstance(metadata, dict):
            return result
        if metadata.get('reason') == 'outside_profile_range':
            return {**result, 'reason': 'outside_profile_range'}
        if (metadata.get('status') != 'ok' or metadata.get('calculation_branch') != 'trained_model'
                or type(value) not in (int, float) or not 0 < value < math.inf):
            return result
        row = {
            'raw_dlnm_rr': metadata.get('raw_dlnm_rr'),
            'is_cases_60plus_aligned': metadata.get('is_cases_60plus_aligned'),
            'outcome_scope': metadata.get('outcome_scope'),
            'dlnm_calculation_branch': metadata['calculation_branch'],
        }
        reference = aligned_reference({'status': 'ok', 'disease_risks': {'all': row}})
        if not reference:
            return {**result, 'reason': 'unverified_outcome'}
        return {**result, 'status': 'ok', 'reason': None, 'population_reference': reference,
                'curve_evidence': row}

    def get_rules_version(self):
        """获取规则库版本"""
        return {
            'version': self.rules_version,
            'total_rules': len(self.recommendation_rules),
            'categories': list(set(r['category'] for r in self.recommendation_rules.values())),
        }


# 单例实例
_chronic_service = None


def get_chronic_service():
    """获取慢病风险服务单例"""
    global _chronic_service
    if _chronic_service is None:
        _chronic_service = ChronicRiskService()
    return _chronic_service


# 测试代码
if __name__ == '__main__':
    print("=" * 60)
    print("慢病风险预测服务测试")
    print("=" * 60)
    
    service = ChronicRiskService()
    
    print("\n规则库版本:")
    print(json.dumps(service.get_rules_version(), ensure_ascii=False, indent=2))
    
    print("\n个体风险预测测试:")
    
    # 测试用例1：老年高血压患者 + 高温天气
    user1 = {'age': 72, 'chronic_diseases': ['高血压', '冠心病']}
    weather1 = {'temperature': 35, 'humidity': 85, 'aqi': 80}
    
    result1 = service.predict_individual_risk(user1, weather1)
    print("\n用例1：72岁高血压冠心病患者 + 35°C高温")
    print(f"  总体风险: {result1['overall_risk']['level']} (RR={result1['overall_risk']['rr']})")
    print("  建议:")
    for rec in result1['recommendations']:
        print(f"    [{rec['priority']}] {rec['advice']}")
    
    # 测试用例2：老年COPD患者 + 低温天气
    user2 = {'age': 68, 'chronic_diseases': ['COPD', '慢性支气管炎']}
    weather2 = {'temperature': 2, 'humidity': 60, 'aqi': 120}
    
    result2 = service.predict_individual_risk(user2, weather2)
    print("\n用例2：68岁COPD患者 + 2°C低温 + AQI 120")
    print(f"  总体风险: {result2['overall_risk']['level']} (RR={result2['overall_risk']['rr']})")
    print("  建议:")
    for rec in result2['recommendations']:
        print(f"    [{rec['priority']}] {rec['advice']}")
    
    print("\n人群分层风险预测:")
    pop_result = service.predict_population_risk({}, weather1)
    print(f"  最高风险人群: {pop_result['overall_summary']['highest_risk_group']}")
    print(f"  最高RR: {pop_result['overall_summary']['highest_rr']}")
    print("  高危人群:")
    for group in pop_result['high_risk_groups']:
        print(f"    - {group['group']}: RR={group['rr']:.2f}")

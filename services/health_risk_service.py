# -*- coding: utf-8 -*-
"""个人天气行动参考。症状优先，缺项单列，药事准备独立于天气评分。"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from flask import current_app, has_app_context
from sqlalchemy.exc import SQLAlchemyError

from core.constants import (
    CHRONIC_OPTIONS,
    INDOOR_COOLING_CODES,
    INDOOR_HEATING_CODES,
    MEDICATION_CLASS_CODES,
    RISK_TAG_OPTIONS,
    RISK_TAG_TO_CHRONIC_SYNONYMS,
)
from core.db_models import Community
from core.heat_inputs import (
    daily_extremes, feels_hot_detail, measurement, observed_temperature, parse_stamp, recent, trusted, verified_air, wind_speed_ms,
)
from core.normalization import (
    checked_medication_codes,
    compute_layer1_weather_hazard,
    compute_layer2_exposure_modulation,
    compute_layer3_vulnerability,
    compute_layer5_aps,
    evaluate_fan_safety_quadrant,
    wind_chill_c,
)
from core.time_utils import utcnow
from core.weather import (
    is_live_observational_weather,
    normalize_weather_observed_at,
    weather_source_label,
)
from services.emergency_triage import screening_safety_gate
from utils.parsers import safe_json_loads


_LOCAL = ZoneInfo('Asia/Shanghai')
_SCREENING_OPTIONS = {
    'symptom_level': ('none', 'mild', 'moderate', 'severe'),
    'outdoor_exposure': ('low', 'medium', 'high'),
    'hydration': ('good', 'normal', 'poor'),
    'medication_adherence': ('good', 'partial', 'poor', 'not_applicable'),
    'sleep_quality': ('good', 'fair', 'poor'),
}
_HOLD_MESSAGES = {
    'age_unknown': '请核对年龄后再评估。取药和储运安排仍可先核对。',
    'invalid_screening': '请核对这次筛查的每一项选择。',
    'invalid_profile': '请核对健康档案中的选项。',
    'incomplete_components': '本次评估的资料不完整，请先核对已知的天气和准备事项。',
    'mock_weather_rejected': '当前没有可核实的实况，暂不评分。',
    'missing_or_invalid_weather': '天气正在更新，本次评估暂未完成。取药和储运安排仍可先核对。',
}
_FLUID_RESTRICTED_KEYWORDS = ('心力衰竭', '心衰', '肾病', '慢性肾病', '透析', '尿毒症')
_NO_SELF_STOP_NOTICE = '严禁自行停药或调整剂量，如需调整请携带药单联系医师或药师评估。'



_COMMUNITY_BOUNDS = {
    'elderly_ratio': (0, 1), 'chronic_disease_ratio': (0, 1),
    'medical_accessibility': (0, 100), 'env_quality_score': (0, 100),
}


def _checked_indicators(values):
    if type(values) is not dict or set(values) != set(_COMMUNITY_BOUNDS):
        return None
    parsed = {key: measurement(values[key], *bounds) for key, bounds in _COMMUNITY_BOUNDS.items()}
    return parsed if all(value is not None for value in parsed.values()) else None


def verified_resident_profile(community_name, now=None):
    """只接受服务端登记的同名常住人口汇总。旧表曾含就诊条数，不能作为人口来源。

    扩展按本地日期取数，四项指标必须全部核实或明确为 None。
    人口的统计日期和实际可用时间分别校验并保留，核验失败不暴露输入原文。
    """
    if not has_app_context() or not isinstance(community_name, str) or not community_name.strip():
        return {}
    reader = current_app.extensions.get('community_profile_summary')
    current = parse_stamp(utcnow() if now is None else now)
    if not callable(reader) or current is None:
        return {}
    try:
        today = current.astimezone(_LOCAL).date()
        packet = reader(community_name, today)
    except Exception:
        return {}
    fields = {'community', 'scope', 'population', 'as_of', 'available_at', 'verified', 'indicators'}
    if type(packet) is not dict or set(packet) != fields:
        return {}
    if (packet['community'] != community_name or packet['scope'] != 'residents'
            or packet['verified'] is not True or type(packet['population']) is not int
            or not 0 < packet['population'] < 2 ** 63 or type(packet['as_of']) is not str
            or type(packet['available_at']) is not str):
        return {}
    available = parse_stamp(packet['available_at'])
    if not available or available > current:
        return {}
    try:
        census = date.fromisoformat(packet['as_of'])
        if census.isoformat() != packet['as_of'] or census > available.astimezone(_LOCAL).date():
            return {}
    except (ValueError, OverflowError):
        return {}
    indicators = _checked_indicators(packet['indicators'])
    if packet['indicators'] is not None and indicators is None:
        return {}
    return {
        'community': community_name, 'population': packet['population'],
        'as_of': census.isoformat(), 'available_at': available.isoformat(), 'indicators': indicators,
    }


class HealthRiskService:
    """健康风险评估服务类"""

    def __init__(self):
        self.model_version = 'health-risk-holistic-5layer-3.1'

    # ---------------------------
    # 社区脆弱性（兼容旧接口）
    # ---------------------------
    def calculate_community_vulnerability_index(self, community_data):
        """兼容旧权重，仅接受四项完整指标，不推断缺失值或合法性。"""
        values = _checked_indicators(community_data)
        if values is None:
            return {
                'status': 'unavailable', 'reason': 'missing_or_invalid_indicators',
                'vulnerability_index': None, 'risk_level': None, 'level': None, 'breakdown': {},
            }
        elderly_ratio, chronic_ratio = values['elderly_ratio'], values['chronic_disease_ratio']
        medical_accessibility, env_quality = values['medical_accessibility'], values['env_quality_score']

        aging_score = elderly_ratio * 100.0 * 0.30
        disease_score = chronic_ratio * 100.0 * 0.35
        medical_score = (100.0 - medical_accessibility) * 0.20
        env_score = (100.0 - env_quality) * 0.15

        vulnerability_index = self._clamp(aging_score + disease_score + medical_score + env_score, 0.0, 100.0)
        risk_level = self._bucket_three(vulnerability_index, low=30.0, high=60.0, labels=('低', '中', '高'))

        return {
            'status': 'ok', 'method': 'legacy_weighted_reference',
            'vulnerability_index': round(vulnerability_index, 2),
            'risk_level': risk_level,
            'level': risk_level,
            'breakdown': {
                'aging_score': round(aging_score, 2),
                'disease_score': round(disease_score, 2),
                'medical_score': round(medical_score, 2),
                'env_score': round(env_score, 2),
            },
        }

    # ---------------------------
    # 个人风险评估（五层归一化主入口）
    # ---------------------------
    def assess_personal_weather_health_risk(self, user_profile, weather_data, screening=None):
        """先分流，再按可验证输入分项计算。社区资料和门诊模型均不参与个人评分。"""
        gate = screening_safety_gate(screening)
        if gate:
            return {
                **self._no_score('needs_attention', gate['code'], gate['title']),
                'safety_gate': gate,
                'recommendations': [
                    {'priority': 'urgent', 'category': '先处理不适', 'advice': action}
                    for action in gate['actions']
                ],
                'explain': {'actions': gate['actions'], 'reasons': [], 'escalation': []},
            }

        profile = self._normalize_user_profile(user_profile)
        screening_data = self.validate_screening(screening)
        if screening_data is None:
            return self._preparation_only(profile, 'invalid_screening')
        if profile['age'] is None:
            return self._preparation_only(profile, 'age_unknown', screening_data)
        if profile['invalid_history']:
            return self._preparation_only(profile, 'invalid_profile', screening_data)
        weather = self._parse_weather_strict(weather_data)
        if weather is None:
            mock = isinstance(weather_data, dict) and (weather_data.get('is_mock') or weather_data.get('is_demo'))
            return self._preparation_only(
                profile, 'mock_weather_rejected' if mock else 'missing_or_invalid_weather', screening_data
            )

        from services.agriculture_workbench import extract_closed_agricultural_exposure_summary
        from services.weather_service import WeatherService

        layer1 = compute_layer1_weather_hazard(
            temp_c=weather['temperature'],
            tmax_c=weather['temperature_max'],
            tmin_c=weather['temperature_min'],
            rh_pct=weather['humidity'],
            wind_ms=weather['wind_speed_ms'],
            aqi=weather['aqi'],
            pm25=weather['pm25'],
            air_quality_available=weather['air_quality_available'],
        )
        if layer1.get('status') != 'ok' or layer1.get('H_t') is None:
            return self._preparation_only(profile, 'missing_or_invalid_weather', screening_data)

        h_t = layer1['H_t']
        comp = layer1['components']
        h_heat, h_cold = comp['heat'], comp['cold']
        season = self._determine_season_mode(
            temp_c=weather['temperature'],
            tmax_c=weather['temperature_max'],
            tmin_c=weather['temperature_min'],
            h_heat=h_heat,
            h_cold=h_cold,
        )

        # 户外时长和净工作时长都只供安排使用，不能由分钟推定逐时劳动强度。
        agri_summary = extract_closed_agricultural_exposure_summary(user_id=profile['user_id'])
        hourly = self._hourly_exposure(weather_data)
        layer2 = self._exposure_layer(
            profile, hourly['temperatures_by_hour'], screening_data['sleep_quality'],
            heat=max(h_heat, comp.get('night', 0.)), cold=h_cold,
        )
        layer2.update(hourly)
        layer2['agriculture_duration_used_as_intensity'] = False
        layer2['outdoor_duration_used_as_intensity'] = False
        layer2['self_reported_outdoor_duration'] = screening_data['outdoor_exposure']
        layer2['sleep_basis'] = 'single_self_report' if screening_data['sleep_quality'] else 'unavailable'
        layer3 = self._medication_layer(
            profile, self._compute_orthogonal_v_phys(profile, screening_data),
            season='auto', h_heat=max(h_heat, comp.get('night', 0.)), h_cold=h_cold,
        )
        e_tilde, v_i = layer2.get('E_tilde'), layer3.get('V_i')
        layer5 = compute_layer5_aps(h_t=h_t, e_tilde=e_tilde, v_i=v_i, cap_severity=weather['cap_severity'])
        if layer5.get('status') != 'ok':
            return self._preparation_only(
                profile, 'incomplete_components', screening_data, weather=weather, season=season,
                agriculture=agri_summary, forward_peak=hourly.get('forward_peak'),
            )
        # 沿用原始值分档后的结果，不把显示舍入后的值再送回门槛。
        cap_gate = {
            key: layer5[key] for key in
            ('status', 'score_tier', 'cap_tier', 'cap_severity', 'final_tier', 'cap_upgraded')
        }
        aps = layer5['aps_score']
        level = self._resolve_aps_risk_level(layer5['aps_score_raw'], cap_gate['final_tier'])

        community = self._build_community_context(profile['community'])
        # 只有新鲜且通过验证的空气实况可供开窗提示、慢病参考和主评分共用。
        vent = WeatherService().evaluate_window_ventilation_gate(weather) if weather['air_quality_available'] else None
        preparedness = self.build_routine_and_medication_preparedness(
            profile=profile, weather=weather, season_mode=season, layer3=layer3, ventilation_gate=vent,
        )
        chronic = self._chronic_reference(profile, weather)
        recommendations = self._compose_recommendations(
            preparedness, weather, screening_data, agri_summary, hourly.get('forward_peak'),
        )

        # 使用实际分项与非线性合成结果。不能把线性假设下的残差说成第四项贡献。
        paths = [
            {'name': '天气暴露', 'score': round(h_t * 100, 1)},
            {'name': '作息与居家条件', 'score': round(e_tilde * 100, 1)},
            {'name': '个人敏感度', 'score': round(v_i * 100, 1)},
        ]
        component_scores = {path['name']: path['score'] for path in paths}
        for key, name in (('heat', '热暴露分量'), ('cold', '冷暴露分量'),
                          ('night', '夜间温度分量'), ('air', '空气质量分量')):
            component_scores[name] = round(comp[key] * 100, 1) if key in comp else None

        limitations = []
        if weather['temperature_max'] is None:
            limitations.append('当天的最高温和最低温暂未核实，未评估全天温差及夜间高温。')
        if not weather['air_quality_available']:
            limitations.append('缺少可核实的空气质量实况，空气项未计入。')
        if hourly['hourly_status'] != 'verified_hourly':
            limitations.append('没有完整的逐时资料，时段权重按常规作息估算。')
        if weather['humidity'] is None:
            limitations.append('湿度资料不全，未计算无辐射体感温度或热指数。')
        if weather['wind_speed_ms'] is None:
            limitations.append('风速或单位资料不全，未计算无辐射体感温度或风寒。')
        if screening is None:
            limitations.append('未提交本次自评，未使用筛查项。')
        if layer3['med_input_needs_review']:
            limitations.append('部分用药选项待核对。')
        if layer3['med_profile_status'] == 'unassessed':
            limitations.append('本次没有可核实的本人用药类别，家人档案不会代入。')
        disclaimer = '分数用于安排天气相关照护。尚未按个人健康结局校准。'
        return {
            'status': 'ok',
            'safety_gate': None,
            'action_priority_score': aps,
            'aps_score': aps,
            'final_score': aps,
            'risk_score': aps,
            'risk_level': level,
            'score_role': 'exploratory_action_priority',
            'score_label': '探索性行动优先级评分',
            'score_disclaimer': disclaimer,
            'input_limitations': limitations,
            # 保留原结构供旧端取键，停止输出未经校准的百分比、区间及概率矩阵。
            'risk_interval': {'status': 'uncalibrated', 'low': None, 'high': None},
            'risk_probabilities': {'low': None, 'medium': None, 'high': None, 'is_disease_probability': False},
            'high_risk_probability': None,
            'probability_status': 'uncalibrated',
            'cap_semantics': {'severity': cap_gate['cap_severity'], 'urgency': 'unknown', 'certainty': 'unknown'},
            'cap_gate': cap_gate,
            'impact_likelihood': {'impact_score': None, 'likelihood_score': None, 'matrix_score': None},
            'model_paths': paths,
            'fusion_breakdown': {
                'action_priority_score': aps,
                'final_score': aps,
                'layer1_h_t': h_t,
                'layer2_e_tilde': e_tilde,
                'layer3_v_i': v_i,
                'geometric_index': layer5['geometric_index'],
                'geometric_min': layer5['geometric_min'],
                'physical_floor_100': layer5['physical_floor_100'],
                'community_used_in_score': False,
                'med_prep_used_in_score': False,
            },
            'layer1_weather_hazard': layer1,
            'layer2_exposure_modulation': layer2,
            'layer3_vulnerability': layer3,
            'layer5_aps': layer5,
            'preparedness_checklist': preparedness,
            'routine_preparation': preparedness,
            'fan_safety': preparedness['fan_safety'],
            'ventilation_gate': preparedness['ventilation_gate'],
            'agriculture_exposure': agri_summary,
            'component_scores': component_scores,
            'community_context': community,
            'screening': screening_data,
            'weather': weather,
            'chronic_reference_status': chronic.get('status', 'unavailable'),
            'disease_risks': chronic.get('disease_risks', {}),
            'recommendations': recommendations,
            'explain': {
                'reasons': self._top_component_reasons(component_scores),
                'actions': [item['advice'] for item in recommendations[:6]],
                'escalation': [],
                'disclaimer': disclaimer,
            },
            'rule_version': chronic.get('rule_version'),
            'triggered_rules': chronic.get('triggered_rules', []),
            'methodology': [
                '结合天气、作息和个人敏感度。三项按加权几何式合成，分项不能相加。',
                '天气、作息、敏感度的指数分别为 0.45、0.25、0.30，天气分的 85% 为下限。',
                '未提供逐时活动和居家条件时，采用常规作息估算。户外时长和计划工作分钟只用于安排提醒。',
                '睡眠项只参考当次自评，未测量连续三晚的睡眠。',
                '社区资料、取药和储运核对不参与个人评分。',
            ],
            'model_version': self.model_version,
        }

    def _no_score(self, status, reason, message):
        return {
            'status': status, 'reason': reason,
            'action_priority_score': None, 'aps_score': None, 'final_score': None,
            'risk_score': None, 'risk_level': 'unavailable', 'disease_risks': {},
            'score_role': 'exploratory_action_priority', 'score_disclaimer': message,
            'model_version': self.model_version,
        }

    def _exposure_layer(self, profile, temperatures, sleep, *, heat, cold):
        """固定中性作息基线，按有证据的冷热条件分别核对额外准备需要。"""
        options = dict(hourly_temps=temperatures, sleep_deficit_3d=self._map_screening_sleep_deficit(sleep))
        baseline = compute_layer2_exposure_modulation(season='mild', **options)
        ref = baseline.get('E_tilde')
        if ref is None:
            return baseline
        extra = {}
        for season, signal, key in (('warm', heat, 'indoor_cooling_code'), ('cold', cold, 'indoor_heating_code')):
            if signal <= 0 or (profile.get(key) in (None, 'unknown') and temperatures is None):
                continue
            scenario = compute_layer2_exposure_modulation(season=season, **options, **{key: profile[key]})
            if scenario.get('E_tilde') is None:
                return scenario
            # 只计超出常规基线的部分，上限是对应信号，不给未经核实的防护效果减分。
            extra[season] = min(signal, max(0., scenario['E_tilde'] - ref))
        adjusted = ref + max(extra.values(), default=0.)
        result = dict(baseline, E_tilde=adjusted, exposure_score=adjusted, routine_baseline=ref,
                      hourly_weight_basis='mild', additional_exposure=extra)
        if adjusted > ref:
            result['exposure_mode'] = 'personalized_modulation'
        return result

    @staticmethod
    def _medication_layer(profile, v_phys, **options):
        return compute_layer3_vulnerability(
            v_phys=v_phys,
            medication_class_codes=profile.get('medication_class_codes'),
            invalid_medication_selection=profile.get('invalid_medication_selection', False),
            med_storage_env_code=profile.get('med_storage_env_code'),
            med_supply_buffer_code=profile.get('med_supply_buffer_code'),
            med_climate_review_code=profile.get('med_climate_review_code'),
            **options,
        )

    def preparation_without_weather(self, user_profile, screening):
        """页面无可用气象实况时，仍独立处理本人填写的不适、漏服及备药安排。"""
        gate = screening_safety_gate(screening)
        if gate:
            return self.assess_personal_weather_health_risk(user_profile, None, screening)
        profile = self._normalize_user_profile(user_profile)
        answers = self.validate_screening(screening)
        if answers is None:
            return self._preparation_only(profile, 'invalid_screening')
        reason = 'missing_or_invalid_weather'
        if profile['age'] is None:
            reason = 'age_unknown'
        elif profile['invalid_history']:
            reason = 'invalid_profile'
        return self._preparation_only(profile, reason, answers)

    def _preparation_only(self, profile, reason, screening=None, *, weather=None, season='unknown',
                          agriculture=None, forward_peak=None):
        """资料不全时不补年龄、天气、缺答或药物信息，保留有依据的独立安排。"""
        layer3 = self._medication_layer(profile, None, season='all')
        checklist = self.build_routine_and_medication_preparedness(
            profile=profile, weather=weather, season_mode=season, layer3=layer3,
        )
        recommendations = self._compose_recommendations(
            checklist, weather or {}, screening or {}, agriculture or {}, forward_peak,
        )
        return {
            **self._no_score('unavailable', reason, _HOLD_MESSAGES[reason]),
            'preparedness_checklist': checklist,
            'routine_preparation': checklist,
            'layer3_vulnerability': layer3,
            'ventilation_gate': checklist['ventilation_gate'],
            'recommendations': recommendations,
            'explain': {'reasons': [], 'actions': [item['advice'] for item in recommendations], 'escalation': []},
        }

    @staticmethod
    def _chronic_reference(profile, weather):
        """可选病种参考不得改变主分，也不把模型不可用解释成零风险。"""
        from services.chronic_risk_service import get_chronic_service

        if profile['invalid_medication_selection'] or profile['age'] < 60:
            return {}
        try:
            result = get_chronic_service().predict_individual_risk(
                {key: profile[key] for key in ('age', 'gender', 'chronic_diseases', 'medication_class_codes')},
                weather,
            )
        except (ValueError, TypeError, RuntimeError, LookupError, ArithmeticError, OSError, SQLAlchemyError):
            return {}
        diseases = result.get('disease_risks') if isinstance(result, dict) else None
        if (not isinstance(diseases, dict) or not diseases or result.get('status') != 'ok'
                or not all(isinstance(row, dict) and row.get('dlnm_calculation_branch') == 'trained_model'
                           and row.get('outcome_scope') in ('cases_60plus', 'cases_60plus_dedup')
                           and row.get('is_cases_60plus_aligned') is True
                           for row in diseases.values())):
            return {}
        return result

    # ---------------------------
    # 独立并行四维准备清单（温和天不归零）
    # ---------------------------
    def build_routine_and_medication_preparedness(
        self,
        *,
        profile,
        weather,
        season_mode='mild',
        layer3=None,
        ventilation_gate=None,
        fan_safety=None,
    ):
        """生成不依赖高温/寒潮强度的独立准备清单（温和天也不归零）。"""
        profile = profile or {}
        layer3 = layer3 or self._medication_layer(profile, None)
        med_items = list(layer3.get('static_med_prep_alerts') or [])
        active_meds = list(layer3.get('active_medication_codes') or [])
        if not med_items:
            med_items.append({
                'code': 'MED_ROUTINE_CHECK' if active_meds else 'MED_BASELINE_SAFETY',
                'level': 'low',
                'title': '需要帮忙取药吗？',
                'message': '如有取药计划，请核对时间和余量。保管或运送有疑问时可以问药师。' + _NO_SELF_STOP_NOTICE,
            })

        # 时段只供比较。缺天气时不给“今日温和”判断或虚构推荐时段。
        if not weather or weather.get('temperature') is None:
            season_mode = 'unknown'
        limits = {
            'cold': {'avoid_window': '05:00-09:00', 'indoor_min_temp_c': 18.0, 'inverted_pattern': True},
            'warm': {'avoid_window': '11:00-16:00', 'indoor_min_temp_c': None, 'inverted_pattern': False},
            'mild': {
                'summer_avoid_window': '11:00-16:00', 'winter_avoid_window': '05:00-09:00',
                'indoor_min_temp_c': 18.0,
            },
        }
        guidance = {
            'cold': '早晚可能更冷。请分别核对去程和回程的风力、气温和接送安排。',
            'warm': '请分别查看出门和回程的体感与降雨，再和家人确认时间。',
            'mild': '出门前请和家人核对去程、回程的天气和接送安排。',
            'unknown': '暂时无法确认出行天气。请在出发前重新查看去程和回程的预报。',
        }
        outing_window = {
            **limits.get(season_mode, {}),
            'season_mode': season_mode, 'reference_only': True, 'recommended_windows': [],
            'guidance_zh': guidance.get(season_mode, guidance['unknown']),
        }

        # 3. AQI 门控开闭窗判据
        gate = ventilation_gate or {
            'window_action': 'hold_no_blind_open',
            'allow_open_window': False,
            'force_close_window': False,
            'air_quality_available': False,
            'aqi': None,
            'guidance_zh': '暂时没有可核实的空气质量实况。请查看当地空气质量提示。',
        }

        # 4. 限液慢病补水提示
        diseases_text = ' '.join(profile.get('chronic_diseases') or [])
        fluid_restricted = any(kw in diseases_text for kw in _FLUID_RESTRICTED_KEYWORDS)
        if fluid_restricted:
            hydration_guidance = {
                'fluid_restricted': True,
                'guidance_code': 'FLUID_RESTRICTED_CARE',
                'guidance_zh': (
                    '如医生有饮水限制，请遵医嘱。切勿盲目大量饮水。' + _NO_SELF_STOP_NOTICE
                ),
            }
        else:
            hydration_guidance = {
                'fluid_restricted': False,
                'guidance_code': 'REGULAR_SMALL_SIP_HYDRATION',
                'guidance_zh': '外出前确认途中有饮水和休息的地方。如医生有饮水限制，请遵医嘱。',
            }

        # 5. 电风扇四象限微环境判据
        fan_info = fan_safety or evaluate_fan_safety_quadrant(
            weather.get('temperature') if weather else None,
            weather.get('humidity') if weather else None,
            age=profile.get('age'),
            has_anticholinergic=layer3.get('has_anticholinergic', False),
        )

        items = []
        for med_item in med_items:
            items.append({
                'category': med_item['title'].removeprefix('曾填'),
                'priority': med_item['level'],
                'code': med_item['code'],
                'message': med_item['message'],
            })
        items.append({
            'category': '出门和回程',
            'priority': 'medium',
            'code': f"OUTING_{outing_window['season_mode'].upper()}",
            'message': outing_window['guidance_zh'],
        })
        items.append({
            'category': '开窗通风',
            'priority': 'high' if gate.get('force_close_window') else 'low',
            'code': str(gate.get('window_action', 'hold')).upper(),
            'message': gate['guidance_zh'],
        })
        items.append({
            'category': '饮水安排',
            'priority': 'high' if fluid_restricted else 'low',
            'code': hydration_guidance['guidance_code'],
            'message': hydration_guidance['guidance_zh'],
        })
        if fan_info.get('status') == 'ok' and (
            not fan_info.get('fan_allowed') or not fan_info.get('fan_alone_sufficient') or season_mode == 'warm'
        ):
            items.append({
                'category': '室内降温',
                'priority': 'high' if not fan_info.get('fan_allowed') else 'medium',
                'code': fan_info.get('guidance_code', 'FAN_SAFETY'),
                'message': fan_info['guidance_zh'],
            })

        return {
            'non_zero_in_mild_weather': True,
            'medication_preparedness': {
                'med_profile_status': layer3.get('med_profile_status', 'unassessed'),
                'active_medication_codes': active_meds,
                'triple_whammy_detected': bool(layer3.get('triple_whammy_detected')),
                'medication_combination': layer3.get('medication_combination', 'unknown'),
                'med_input_needs_review': layer3.get('med_input_needs_review', False),
                'has_anticholinergic': bool(layer3.get('has_anticholinergic')),
                'alerts': med_items,
                'safety_notice': _NO_SELF_STOP_NOTICE,
            },
            'outing_window': outing_window,
            'ventilation_gate': gate,
            'hydration_guidance': hydration_guidance,
            'fan_safety': fan_info,
            'items': items,
        }

    # ---------------------------
    # 兼容旧接口（已废弃）
    # ---------------------------
    def assess_user_risk(self, user_id):
        """旧接口：保留兼容。"""
        del user_id
        return None

    def generate_community_risk_map_data(self):
        """旧接口：保留兼容。"""
        return []

    # ---------------------------
    # 内部工具函数
    # ---------------------------
    @staticmethod
    def _normalize_user_profile(user_profile):
        """仅传递闭合枚举。没有年龄时不自动代入成年人或老人的年龄。"""
        profile = user_profile if isinstance(user_profile, Mapping) else {}
        age = profile.get('age')
        if isinstance(age, str) and age.strip().isdecimal() and len(age.strip()) <= 3:
            age = int(age)
        if type(age) is not int or not 1 <= age <= 150:
            age = None

        def choices(key, allowed):
            values = profile.get(key)
            if values is None or values == '':
                return [], True
            if isinstance(values, str):
                values = safe_json_loads(values, {})
            if not isinstance(values, (list, tuple)):
                return [], False
            if any(not isinstance(item, str) or item.strip() not in allowed for item in values):
                return [], False
            return list(dict.fromkeys(v.strip() for v in values)), True

        known = set(CHRONIC_OPTIONS) | set(_FLUID_RESTRICTED_KEYWORDS) | {'慢性支气管炎'}
        for synonyms in RISK_TAG_TO_CHRONIC_SYNONYMS.values():
            known.update(synonyms)
        diseases, known_history = choices('chronic_diseases', known)
        tags, known_tags = choices('risk_tags', RISK_TAG_OPTIONS)
        raw_meds = profile.get('medication_class_codes')
        if isinstance(raw_meds, str):
            raw_meds = [raw_meds] if raw_meds in MEDICATION_CLASS_CODES else safe_json_loads(raw_meds, {})
        med_status, codes = checked_medication_codes(raw_meds)

        def control(key, allowed):
            value = profile.get(key)
            return value if isinstance(value, str) and value in allowed else None

        uid = profile.get('user_id')
        community = profile.get('community')
        return {
            'user_id': uid if type(uid) is int and uid > 0 else None,
            'age': age,
            'gender': control('gender', ('男', '女', '男性', '女性')) or '未知',
            'community': community.strip() if isinstance(community, str) else '',
            'invalid_history': not known_history or not known_tags,
            'has_chronic_disease': profile.get('has_chronic_disease') is True or bool(diseases),
            'chronic_diseases': diseases,
            'risk_tags': tags,
            'medication_class_codes': codes,
            'invalid_medication_selection': med_status == 'needs_review',
            # 三个枚举交给同一处校验，保留非法与缺失之间的区别，绝不回显原值。
            'med_storage_env_code': profile.get('med_storage_env_code'),
            'med_supply_buffer_code': profile.get('med_supply_buffer_code'),
            'med_climate_review_code': profile.get('med_climate_review_code'),
            'indoor_cooling_code': control('indoor_cooling_code', INDOOR_COOLING_CODES),
            'indoor_heating_code': control('indoor_heating_code', INDOOR_HEATING_CODES),
        }

    @staticmethod
    def validate_screening(screening):
        """不提交筛查时只使用已知档案。一旦提交，各项必须单选完整。"""
        if screening is None:
            return dict.fromkeys(_SCREENING_OPTIONS)
        if not isinstance(screening, Mapping):
            return None
        data = {}
        for key, allowed in _SCREENING_OPTIONS.items():
            values = screening.getlist(key) if hasattr(screening, 'getlist') else [screening.get(key)]
            if len(values) != 1 or not isinstance(values[0], str):
                return None
            value = values[0].strip().lower()
            if value not in allowed:
                return None
            data[key] = value
        return data

    def _parse_weather_strict(self, weather_data):
        """温度和空气分别核验。缺测、未知来源、无时间、预报或模拟数据不作实况。"""
        if not isinstance(weather_data, dict) or weather_data.get('is_forecast'):
            return None
        observed = observed_temperature(weather_data)
        if observed is None or not is_live_observational_weather(weather_data):
            return None
        low, high = daily_extremes(weather_data)
        observed_at = self._parse_timestamp(normalize_weather_observed_at(weather_data['observed_at']))
        if not observed_at or observed_at.date() != utcnow().astimezone(_LOCAL).date():
            return None
        speed = wind_speed_ms(weather_data)
        measures = {
            'temperature': observed, 'temperature_min': low, 'temperature_max': high,
            'humidity': measurement(weather_data.get('humidity'), 0, 100),
            'pressure': measurement(weather_data.get('pressure'), 800, 1100),
            'wind_speed': speed, 'wind_speed_ms': speed, 'wind_speed_unit': 'm/s' if speed is not None else None,
            'temperature_range_date': weather_data.get('temperature_range_date') if low is not None else None,
            'temperature_range_source': 'daily' if low is not None else None,
            'temperature_range_updated_at': (
                normalize_weather_observed_at(weather_data.get('temperature_range_updated_at'))
                if low is not None else None
            ),
        }
        available = verified_air(weather_data)
        aqi = measurement(weather_data.get('aqi'), 0, 500) if available else None
        pm25 = measurement(weather_data.get('pm25'), 0, 1000) if available else None
        severity = weather_data.get('cap_severity') or weather_data.get('official_warning_severity')
        return {
            **measures,
            'data_source': weather_source_label(weather_data),
            'observed_at': normalize_weather_observed_at(weather_data['observed_at']),
            'aqi': aqi, 'pm25': pm25,
            'aqi_standard': 'cn-mee' if available else None,
            'air_quality_available': available,
            'air_observed_at': normalize_weather_observed_at(weather_data['air_observed_at']) if available else None,
            'is_forecast': False,
            'is_mock': False,
            'cap_severity': severity if weather_data.get('cap_verified') is True
                            and severity in ('Extreme', 'Severe', 'Moderate', 'Minor') else None,
        }

    def _compute_orthogonal_v_phys(self, profile, screening):
        """计算去重同义风险标签后的单层生理脆弱度 v_phys ∈ [0, 1]。"""
        suscept = self._calc_personal_susceptibility_score(profile)
        # 检查非同义风险标签增量（防止高血压与心脑血管敏感重复加分）
        diseases = profile.get('chronic_diseases') or []
        norm_diseases = {d.lower() for d in diseases}
        extra_tag_count = 0
        for tag in profile.get('risk_tags') or []:
            syns = RISK_TAG_TO_CHRONIC_SYNONYMS.get(tag)
            if syns and any(s.lower() in d or d in s.lower() for s in syns for d in norm_diseases):
                continue
            extra_tag_count += 1
        suscept_with_tags = self._clamp(suscept + min(12.0, extra_tag_count * 4.0), 0.0, 100.0)

        symptom_map = {'none': 0.0, 'mild': 30.0}
        hydration_map = {'good': 0.0, 'normal': 12.0, 'poor': 40.0}
        adherence_map = {'good': 0.0, 'partial': 20.0, 'poor': 42.0}
        screen_vuln = (
            0.55 * symptom_map.get(screening.get('symptom_level'), 0.0)
            + 0.25 * hydration_map.get(screening.get('hydration'), 0.0)
            + 0.20 * adherence_map.get(screening.get('medication_adherence'), 0.0)
        )
        v_phys = max(suscept_with_tags / 100.0, (0.72 * suscept_with_tags + 0.28 * screen_vuln) / 100.0)
        return self._clamp(v_phys, 0.0, 1.0)

    @staticmethod
    def _determine_season_mode(*, temp_c, tmax_c, tmin_c, h_heat, h_cold):
        if (tmin_c is not None and tmin_c <= 5.0) or (temp_c <= 8.0 and h_cold >= h_heat):
            return 'cold'
        if h_heat > 0.0 or temp_c >= 26.0 or (tmax_c is not None and tmax_c >= 28.0):
            return 'warm'
        return 'mild'

    @staticmethod
    def _parse_timestamp(value):
        """拒绝日期、无时区时间和溢出时间。"""
        stamp = parse_stamp(value) if isinstance(value, str) else None
        try:
            return stamp.astimezone(_LOCAL) if stamp is not None else None
        except (ValueError, OverflowError):
            return None

    @classmethod
    def _hourly_exposure(cls, raw_weather):
        """先在真实时间轴上核对连续性，再把温度与完整时间对齐到本地钟点。"""
        def missing(reason):
            return {
                'hourly_status': reason, 'hourly_times_by_hour': None, 'temperatures_by_hour': None,
                'hourly_update_time': None, 'hourly_update_time_kind': None, 'forward_peak': None,
            }

        if not trusted(raw_weather):
            return missing('hourly_unavailable')
        series = raw_weather.get('hourly_series')
        if not isinstance(series, list) or len(series) != 24:
            return missing('hourly_incomplete')
        points = {}
        source = weather_source_label(raw_weather)
        kind = 'provider' if source == 'QWeather' else 'retrieved'
        updated = None
        now = utcnow()
        for row in series:
            if isinstance(row, dict) and row.get('temperature_unit', '°C') != '°C':
                return missing('hourly_invalid_temperature')
            if not trusted(row) or row.get('data_source') != source:
                return missing('hourly_unverified')
            if row.get('update_time_kind') != kind:
                return missing('hourly_unknown_update_kind')
            issued = parse_stamp(row.get('update_time'))
            if not recent(issued, at=now):
                return missing('hourly_not_fresh')
            if updated is not None and updated != issued:
                return missing('hourly_mixed_updates')
            updated = issued
            stamp = cls._parse_timestamp(row.get('time'))
            if stamp is None or stamp.minute or stamp.second or stamp.microsecond or stamp in points:
                return missing('hourly_invalid_time')
            if 'fxTime' in row and cls._parse_timestamp(row['fxTime']) != stamp:
                return missing('hourly_invalid_time')
            temp = measurement(row.get('temperature'))
            if temp is None or ('temp' in row and measurement(row['temp']) != temp):
                return missing('hourly_invalid_temperature')
            points[stamp] = temp
        start = min(points)
        current = now.astimezone(_LOCAL).replace(minute=0, second=0, microsecond=0)
        if start not in (current, current + timedelta(hours=1)):
            return missing('hourly_outside_window')
        if max(points) - start != timedelta(hours=23):
            return missing('hourly_gap')
        stamps = sorted(points, key=lambda stamp: stamp.hour)
        # 当前整点可以作为作息起点。出行提示只看现在或稍后的预报。
        peak_time = min((stamp for stamp in stamps if stamp >= now), key=lambda t: (-points[t], t))
        return {
            'hourly_status': 'verified_hourly',
            'hourly_update_time_kind': kind, 'hourly_update_time': updated.astimezone(_LOCAL).isoformat(),
            'forward_peak': {'time': peak_time.isoformat(), 'temperature': points[peak_time]},
            'hourly_times_by_hour': [stamp.isoformat() for stamp in stamps],
            'temperatures_by_hour': [points[stamp] for stamp in stamps],
        }

    @classmethod
    def _extract_hourly_24_temps(cls, raw_weather):
        """兼容旧调用，拒绝没有时间的温度列表。"""
        return cls._hourly_exposure(raw_weather)['temperatures_by_hour']

    @staticmethod
    def _map_screening_sleep_deficit(sleep_quality):
        if sleep_quality == 'good':
            return [0.0]
        if sleep_quality == 'poor':
            return [0.75]
        if sleep_quality == 'fair':
            return [0.35]
        return None

    @staticmethod
    def _resolve_aps_risk_level(aps_score, final_tier):
        if aps_score >= 70.0 or (final_tier is not None and final_tier >= 4):
            return '高风险'
        if aps_score >= 40.0 or (final_tier is not None and final_tier >= 2):
            return '中风险'
        return '低风险'

    def _calc_personal_susceptibility_score(self, profile):
        age = profile['age']
        if age >= 80:
            age_score = 95.0
        elif age >= 70:
            age_score = 78.0
        elif age >= 60:
            age_score = 62.0
        elif age >= 45:
            age_score = 45.0
        else:
            age_score = 28.0

        disease_count = len(profile['chronic_diseases'])
        chronic_score = 12.0 if disease_count == 0 else self._clamp(45.0 + disease_count * 14.0, 45.0, 98.0)

        gender = profile['gender']
        male_cardio_bonus = 8.0 if gender in {'男', '男性'} and age >= 55 else 0.0
        female_elder_bonus = 5.0 if gender in {'女', '女性'} and age >= 70 else 0.0

        return self._clamp(
            0.55 * age_score + 0.40 * chronic_score + male_cardio_bonus + female_elder_bonus,
            0.0,
            100.0,
        )

    def _build_community_context(self, community_name):
        """社区表只核对名称。居民、就诊两个口径均须独立验证。"""
        matched = False
        source = 'user_profile_missing' if not community_name else 'unmatched_community'
        if community_name and has_app_context():
            try:
                matched = Community.query.with_entities(Community.id).filter_by(name=community_name).first() is not None
                if matched:
                    source = 'community_table'
            except SQLAlchemyError:
                source = 'unavailable_query_failed'

        snapshot = verified_resident_profile(community_name) if matched else {}
        population = snapshot.get('population')
        indicators = snapshot.get('indicators') or {}
        reference = self.calculate_community_vulnerability_index(indicators)
        vi = reference['vulnerability_index']
        burden = self._community_recent_burden(community_name, population)
        missing, warnings = [], []
        if population is None:
            missing.append('population')
            warnings.append('社区人口待核实，每千人负担无法计算。')
        if vi is None:
            missing.append('vulnerability_index')
            warnings.append('社区脆弱性资料待核实。')
        if not burden['available']:
            missing.append('burden_score')
            warnings.append('近 30 日完整汇总待核实，不影响个人行动评分。')

        return {
            'community': community_name if matched else '未核实' if community_name else '未设置',
            'source': source,
            'population': population,
            'elderly_ratio': indicators.get('elderly_ratio'),
            'chronic_disease_ratio': indicators.get('chronic_disease_ratio'),
            'vulnerability_index': vi,
            'vulnerability_source': 'verified_resident_profile' if vi is not None else 'missing',
            'vulnerability_level': reference['risk_level'],
            'vulnerability_method': reference.get('method'),
            'population_available': population is not None,
            'population_source': 'verified_resident_profile' if population else 'missing',
            'population_as_of': snapshot.get('as_of'),
            'population_available_at': snapshot.get('available_at'),
            'burden_source': burden['reason'],
            'burden_available': burden['available'],
            'cases_30d': burden['cases'],
            'burden_per_1000': burden['per_1000'],
            'burden_score': None,
            'used_in_score': False,
            'imputed': False, 'imputed_fields': [], 'missing_fields': missing, 'warnings': warnings,
        }

    @classmethod
    def _community_recent_burden(cls, community_name, population):
        """与可选的服务端读口核对同一社区、分母、封闭字段和完整本地自然日。"""
        def hold(code):
            return {'cases': None, 'per_1000': None, 'available': False, 'reason': code}

        if not community_name or type(population) is not int or population <= 0:
            return hold('unavailable_missing_population')
        reader = current_app.extensions.get('community_visit_summary') if has_app_context() else None
        if not callable(reader):
            return hold('unavailable_no_coverage')
        now = utcnow()
        today = now.astimezone(_LOCAL).date()
        start, end = today - timedelta(days=30), today - timedelta(days=1)
        try:
            packet = reader(community_name, start, end)
        except Exception:
            return hold('unavailable_query_failed')
        fields = {'community', 'population', 'first_date', 'last_date', 'available_at',
                  'complete_days', 'deduplicated', 'verified', 'scope', 'visits'}
        if type(packet) is not dict or set(packet) != fields:
            return hold('unavailable_no_coverage')
        available = cls._parse_timestamp(packet['available_at'])
        total = packet['visits']
        if (packet['community'] != community_name or packet['scope'] != 'community_visits'
                or type(packet['population']) is not int or packet['population'] != population
                or packet['first_date'] != start.isoformat() or packet['last_date'] != end.isoformat()
                or not available or available > now or available.date() != today
                or type(packet['complete_days']) is not int or packet['complete_days'] != 30
                or packet['deduplicated'] is not True or packet['verified'] is not True
                or type(total) is not int or not 0 <= total < 2 ** 63):
            return hold('unavailable_no_coverage')
        per_1000 = total * 1000 / population
        return {
            'cases': total, 'per_1000': round(per_1000, 3),
            'available': True, 'reason': 'verified_community_30d',
        }

    @staticmethod
    def _compose_recommendations(preparedness, weather, screening, agriculture, forward_peak=None):
        """准备事项按具体条件排列，不把未校准的分档推算成应急事件。"""
        result = []

        def add(category, advice, priority='medium'):
            result.append({'category': category, 'priority': priority, 'advice': advice})

        if screening.get('symptom_level') == 'mild':
            add('身体不适', '如不适持续或加重，请及时就医。紧急情况请立即拨打 120。', 'high')
        # 将同一时段的预报与实况并排陈述，不重复给出去程、回程三条相同建议。
        hot_now = weather.get('temperature') is not None and weather['temperature'] >= 35
        hot_today = weather.get('temperature_max') is not None and weather['temperature_max'] >= 35
        hot_hour = forward_peak and forward_peak['temperature'] >= 35
        cold_now = weather.get('temperature') is not None and weather['temperature'] <= 5
        cold_today = weather.get('temperature_min') is not None and weather['temperature_min'] <= 5
        current = weather.get('temperature')
        wind = weather.get('wind_speed_ms')
        feels_hot = feels_hot_detail(current, weather.get('humidity'), wind)
        chill = wind_chill_c(current, wind)
        feels_cold = chill is not None and chill <= 5 and chill < current
        if hot_now or hot_today or hot_hour or feels_hot:
            details = []
            if feels_hot:
                details.append('现在' + feels_hot)
            if hot_now:
                details.append(f"现在气温 {weather['temperature']:g}°C")
            if hot_today:
                details.append(f"今天预报最高 {weather['temperature_max']:g}°C")
            if hot_hour:
                stamp = datetime.fromisoformat(forward_peak['time'])
                details.append(f"{stamp:%m月%d日 %H:%M} 预报 {forward_peak['temperature']:g}°C")
            title = '当前高温' if hot_now else '今天的高温' if hot_today else '当前体感' if feels_hot else '出门时段'
            add(title, '，'.join(details) + '。请和家人核对去程和回程，尽量避开高温时段。', 'high')
        if cold_now or cold_today or feels_cold:
            details = []
            if cold_now or feels_cold:
                details.append(f"现在气温 {current:g}°C")
            if feels_cold:
                details.append(f'风寒体感约 {chill:.1f}°C')
            if cold_today:
                details.append(f"今天预报最低 {weather['temperature_min']:g}°C")
            title = '当前低温' if cold_now else '当前风寒' if feels_cold else '今天的低温'
            add(title, '，'.join(details) + '。请核对往返时的风力和接送安排。', 'high')
        if wind is not None and wind > 10:
            add('出行风力', f'实况风速 {wind:.1f} m/s。请核对当地大风预警和沿途情况。', 'high')
        if screening.get('outdoor_exposure') == 'high':
            add('长时间在户外', '今天在户外超过 3 小时。请核对途中休息的地方，和家人约好联系时间。')
        if screening.get('medication_adherence') in ('partial', 'poor'):
            add('用药安排', '如有漏服，请向医生或药师核对。' + _NO_SELF_STOP_NOTICE, 'high')
        agriculture = agriculture if isinstance(agriculture, Mapping) else {}
        minutes = agriculture.get('planned_work_minutes')
        if (agriculture.get('enabled') is True and agriculture.get('source') == 'owned_plan_summary'
                and agriculture.get('exposure_mode') == 'planned_work_duration'
                and type(minutes) in (int, float) and 0 < minutes <= 1440):
            duration = '不足 1' if minutes < 1 else f'约 {round(minutes)}'
            add('农活安排', f'本人今天的计划净工作时间{duration} 分钟。请核对开工和结束时的天气、休息条件和换人安排。')

        for item in preparedness['items']:
            if item['code'].startswith('OUTING_') and (
                hot_now or hot_today or hot_hour or cold_now or cold_today or feels_cold or feels_hot
            ):
                continue
            add(item['category'], item['message'], item['priority'])

        order = {'urgent': 0, 'high': 1, 'medium': 2, 'low': 3}
        result.sort(key=lambda item: order.get(item['priority'], 4))
        return result

    @staticmethod
    def _top_component_reasons(component_scores):
        names = ('热暴露分量', '冷暴露分量', '夜间温度分量', '空气质量分量', '作息与居家条件', '个人敏感度')
        values = [(name, component_scores[name]) for name in names if component_scores.get(name) is not None]
        return [
            f'{name}这一项较高' for name, score in sorted(values, key=lambda item: item[1], reverse=True)
            if score >= 35
        ][:4]

    @staticmethod
    def _clamp(value, lower, upper):
        return max(float(lower), min(float(upper), float(value)))

    @staticmethod
    def _bucket_three(score, low, high, labels):
        score = float(score)
        if score < low:
            return labels[0]
        if score < high:
            return labels[1]
        return labels[2]

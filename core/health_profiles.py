# -*- coding: utf-8 -*-
"""Health profile helpers."""
import json
import logging
import math
import re

from core.constants import (
    INDOOR_COOLING_CODES,
    INDOOR_HEATING_CODES,
    MED_CLIMATE_REVIEW_CODES,
    MED_STORAGE_ENV_CODES,
    MED_SUPPLY_BUFFER_CODES,
    RISK_TAG_TO_CHRONIC_SYNONYMS,
)
from core.normalization import checked_medication_codes, compute_layer3_vulnerability
from utils.parsers import (
    parse_int,
    parse_float,
    safe_json_loads,
    compact_dict,
    json_or_none
)
from utils.validators import sanitize_input

logger = logging.getLogger(__name__)


def _parse_chronic_diseases_from_form(form):
    """解析慢病列表（含自由输入）"""
    chronic_diseases = [sanitize_input(d, max_length=50) for d in form.getlist('chronic_diseases') if d]
    chronic_other = sanitize_input(form.get('chronic_disease_other'), max_length=50)
    if chronic_other:
        for item in re.split(r'[，,、\s]+', chronic_other):
            item = sanitize_input(item, max_length=50)
            if item:
                chronic_diseases.append(item)
    return list(dict.fromkeys(chronic_diseases))


def _form_medication_values(form, key):
    if form is None:
        return []
    if hasattr(form, 'getlist'):
        return form.getlist(key)
    value = form.get(key)
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


def medication_form_error(form):
    """同时勾选互斥项、未知代码或重复单选时，拒绝保存且不回显原文。"""
    status, _ = checked_medication_codes(_form_medication_values(form, 'medication_class_codes'))
    if status == 'needs_review':
        return '请核对用药类别。“暂无上述长期用药”不能和其他类别一起选。'
    for key, allowed in (
        ('med_supply_buffer_code', MED_SUPPLY_BUFFER_CODES),
        ('med_storage_env_code', MED_STORAGE_ENV_CODES),
        ('med_climate_review_code', MED_CLIMATE_REVIEW_CODES),
    ):
        values = _form_medication_values(form, key)
        if len(values) > 1 or any(
            not isinstance(item, str) or (item != '' and item not in allowed) for item in values
        ):
            return '请重新核对余药、储药和复核选项，每项只能选一个。'
    return None


def _parse_medication_codes_from_form(form):
    """不拆分自由文本，不把未知选项与 NONE 一起保存。"""
    return checked_medication_codes(_form_medication_values(form, 'medication_class_codes'))[1]


def _parse_closed_code_from_form(form, field_name, allowed_codes):
    """读取并校验单个闭合枚举字段；非白名单值返回 None。"""
    if form is None:
        return None
    raw = form.get(field_name)
    if raw is None:
        return None
    code = str(raw).strip()
    if code in allowed_codes:
        return code
    return None


def _build_member_profile_form_payload(form):
    """构建家庭成员画像字段"""
    allergies = sanitize_input(form.get('allergies'), max_length=200)
    medications = sanitize_input(form.get('medications'), max_length=200)
    risk_tags = [sanitize_input(t, max_length=50) for t in form.getlist('risk_tags') if t]
    risk_tags = list(dict.fromkeys([t for t in risk_tags if t]))

    medication_class_codes = _parse_medication_codes_from_form(form)
    med_storage_env_code = _parse_closed_code_from_form(
        form, 'med_storage_env_code', MED_STORAGE_ENV_CODES
    )
    med_supply_buffer_code = _parse_closed_code_from_form(
        form, 'med_supply_buffer_code', MED_SUPPLY_BUFFER_CODES
    )
    med_climate_review_code = _parse_closed_code_from_form(
        form, 'med_climate_review_code', MED_CLIMATE_REVIEW_CODES
    )
    indoor_cooling_code = _parse_closed_code_from_form(
        form, 'indoor_cooling_code', INDOOR_COOLING_CODES
    )
    indoor_heating_code = _parse_closed_code_from_form(
        form, 'indoor_heating_code', INDOOR_HEATING_CODES
    )

    metrics = {}
    bp_sys = parse_int(form.get('bp_sys'))
    bp_dia = parse_int(form.get('bp_dia'))
    if bp_sys and bp_dia:
        metrics['blood_pressure'] = f"{bp_sys}/{bp_dia}"
    blood_sugar = parse_float(form.get('blood_sugar'))
    if blood_sugar is not None:
        metrics['blood_sugar'] = blood_sugar
    heart_rate = parse_int(form.get('heart_rate'))
    if heart_rate is not None:
        metrics['heart_rate'] = heart_rate
    weight = parse_float(form.get('weight'))
    if weight is not None:
        metrics['weight'] = weight

    thresholds = {
        'high_temp': parse_float(form.get('threshold_high_temp')),
        'low_temp': parse_float(form.get('threshold_low_temp')),
        'high_humidity': parse_float(form.get('threshold_high_humidity')),
        'high_aqi': parse_float(form.get('threshold_high_aqi'))
    }
    thresholds = compact_dict(thresholds)

    contact_prefs = {
        'channels': form.getlist('notify_channels'),
        'frequency': sanitize_input(form.get('notify_frequency'), max_length=20),
        'phone': sanitize_input(form.get('contact_phone'), max_length=30),
        'wechat': sanitize_input(form.get('contact_wechat'), max_length=50),
        'emergency_name': sanitize_input(form.get('emergency_name'), max_length=50),
        'emergency_phone': sanitize_input(form.get('emergency_phone'), max_length=30),
        'notify_family': form.get('notify_family') == 'on'
    }
    escalation_days = parse_int(form.get('escalation_days'))
    if escalation_days is not None:
        contact_prefs['escalation_days'] = escalation_days
    contact_prefs = compact_dict(contact_prefs)

    return {
        'allergies': allergies,
        'medications': medications,
        'metrics': json_or_none(metrics),
        'risk_tags': json_or_none(risk_tags),
        'weather_thresholds': json_or_none(thresholds),
        'contact_prefs': json_or_none(contact_prefs),
        'privacy_level': sanitize_input(form.get('privacy_level'), max_length=20) or 'family',
        'share_with_doctor': form.get('share_with_doctor') == 'on',
        'share_with_community': form.get('share_with_community') == 'on',
        'alert_enabled': form.get('alert_enabled') == 'on',
        'quiet_hours': sanitize_input(form.get('quiet_hours'), max_length=20),
        'medication_class_codes': json_or_none(medication_class_codes),
        'med_storage_env_code': med_storage_env_code,
        'med_supply_buffer_code': med_supply_buffer_code,
        'med_climate_review_code': med_climate_review_code,
        'indoor_cooling_code': indoor_cooling_code,
        'indoor_heating_code': indoor_heating_code,
    }


build_member_profile_form_payload = _build_member_profile_form_payload


def _finite_weather_metric(weather, field):
    """安全提取天气有限数值，缺失或非有限值返回 None（绝不转为 0）。"""
    if weather is None:
        return None
    raw = weather.get(field) if isinstance(weather, dict) else getattr(weather, field, None)
    if raw is None or isinstance(raw, bool):
        return None
    val = parse_float(raw)
    if val is None or not math.isfinite(val):
        return None
    return val


def _evaluate_weather_threshold_reasons(thresholds, weather):
    """共享气象阈值比较逻辑（fail-closed：缺失天气指标不按 0 处理）。"""
    if not weather or not isinstance(thresholds, dict) or not thresholds:
        return []
    reasons = []
    temp = _finite_weather_metric(weather, 'temperature')
    humidity = _finite_weather_metric(weather, 'humidity')
    aqi = _finite_weather_metric(weather, 'aqi')

    high_temp = thresholds.get('high_temp')
    low_temp = thresholds.get('low_temp')
    high_humidity = thresholds.get('high_humidity')
    high_aqi = thresholds.get('high_aqi')

    if high_temp is not None and temp is not None and temp >= high_temp:
        reasons.append(f"高温≥{high_temp}°C")
    if low_temp is not None and temp is not None and temp <= low_temp:
        reasons.append(f"低温≤{low_temp}°C")
    if high_humidity is not None and humidity is not None and humidity >= high_humidity:
        reasons.append(f"高湿度≥{high_humidity}%")
    if high_aqi is not None and aqi is not None and aqi >= high_aqi:
        reasons.append(f"AQI≥{high_aqi}")
    return reasons


def reminder_triggered(reminder, weather):
    """判断提醒是否触发（fail-closed：缺失天气指标不按 0 处理）。"""
    if not weather or not reminder.weather_triggers:
        return False, None
    try:
        triggers = json.loads(reminder.weather_triggers)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False, None

    reasons = _evaluate_weather_threshold_reasons(triggers, weather)
    return bool(reasons), '、'.join(reasons) if reasons else None


def member_weather_triggered(profile, weather):
    """判断成员天气触发（fail-closed：缺失天气指标不按 0 处理）。"""
    if not weather or not profile or not profile.weather_thresholds:
        return []
    thresholds = safe_json_loads(profile.weather_thresholds, {})
    return _evaluate_weather_threshold_reasons(thresholds, weather)


def _deduplicate_risk_tags_against_diseases(risk_tags, diseases):
    """剔除与慢病名称同义的 risk_tags，避免慢性病内部重复加分。"""
    normalized_diseases = {str(d).strip().lower() for d in (diseases or []) if str(d).strip()}
    effective = []
    deduped_out = []

    for tag in (risk_tags or []):
        tag_str = str(tag).strip()
        if not tag_str:
            continue
        synonyms = RISK_TAG_TO_CHRONIC_SYNONYMS.get(tag_str)
        is_duplicate = False
        if synonyms and normalized_diseases:
            syn_lower = {s.lower() for s in synonyms}
            for disease in normalized_diseases:
                if disease in syn_lower or any(s in disease or disease in s for s in syn_lower):
                    is_duplicate = True
                    break
        if is_duplicate:
            deduped_out.append(tag_str)
        else:
            effective.append(tag_str)

    return effective, deduped_out


def _extract_profile_closed_med_fields(profile):
    """安全提取闭合药物与储运/微环境码（兼容未包含新字段的 stub 对象）。"""
    if not profile:
        return {
            'medication_class_codes': [],
            'med_storage_env_code': None,
            'med_supply_buffer_code': None,
            'med_climate_review_code': None,
            'indoor_cooling_code': None,
            'indoor_heating_code': None,
        }

    raw_codes = getattr(profile, 'medication_class_codes', None)
    if isinstance(raw_codes, str):
        raw_codes = safe_json_loads(raw_codes, {}) if raw_codes.strip() else []
    status, valid_codes = checked_medication_codes(raw_codes)

    def _valid_enum(attr_name, allowed):
        val = getattr(profile, attr_name, None)
        if val is None:
            return None
        code = str(val).strip()
        return code if code in allowed else None

    return {
        'medication_class_codes': valid_codes,
        'invalid_medication_selection': status == 'needs_review',
        'med_storage_env_code': _valid_enum('med_storage_env_code', MED_STORAGE_ENV_CODES),
        'med_supply_buffer_code': _valid_enum('med_supply_buffer_code', MED_SUPPLY_BUFFER_CODES),
        'med_climate_review_code': _valid_enum('med_climate_review_code', MED_CLIMATE_REVIEW_CODES),
        'indoor_cooling_code': _valid_enum('indoor_cooling_code', INDOOR_COOLING_CODES),
        'indoor_heating_code': _valid_enum('indoor_heating_code', INDOOR_HEATING_CODES),
    }


def compute_member_risk(member, profile):
    """估算成员健康风险（去重同义风险标签并协同 Layer 3 闭合药码脆弱度）。"""
    score = 15
    reasons = []

    age = member.age
    age_known = type(age) is int and 1 <= age <= 150
    if not age_known:
        reasons.append('年龄待核对')
    elif age >= 80:
        score += 30
        reasons.append('高龄')
    elif age >= 70:
        score += 25
        reasons.append('老年')
    elif age >= 60:
        score += 20
        reasons.append('中老年')
    elif age >= 50:
        score += 10

    diseases = safe_json_loads(member.chronic_diseases, [])
    if diseases:
        score += min(30, 8 * len(diseases))
        reasons.append('慢性病')

    risk_tags = []
    metrics = {}
    thresholds = {}
    if profile:
        risk_tags = safe_json_loads(profile.risk_tags, [])
        metrics = safe_json_loads(profile.metrics, {})
        thresholds = safe_json_loads(profile.weather_thresholds, {})

    effective_risk_tags, deduped_tags = _deduplicate_risk_tags_against_diseases(
        risk_tags, diseases
    )
    if effective_risk_tags:
        score += min(20, 5 * len(effective_risk_tags))
        reasons.append('风险标签')

    blood_pressure = metrics.get('blood_pressure')
    if blood_pressure and isinstance(blood_pressure, str):
        try:
            sys_val, dia_val = blood_pressure.split('/')
            sys_val = int(sys_val)
            dia_val = int(dia_val)
            if sys_val >= 140 or dia_val >= 90:
                score += 10
                reasons.append('血压偏高')
        except (ValueError, TypeError) as exc:
            logger.debug("Invalid blood pressure format: %s", exc)

    blood_sugar = metrics.get('blood_sugar')
    if blood_sugar is not None:
        try:
            if float(blood_sugar) >= 7.0:
                score += 10
                reasons.append('血糖偏高')
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid blood sugar format: %s", exc)

    heart_rate = metrics.get('heart_rate')
    if heart_rate is not None:
        try:
            if int(heart_rate) >= 100:
                score += 8
                reasons.append('心率偏快')
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid heart rate format: %s", exc)

    if thresholds:
        if thresholds.get('high_temp') is not None and thresholds.get('high_temp') <= 32:
            score += 6
            reasons.append('高温敏感')
        if thresholds.get('low_temp') is not None and thresholds.get('low_temp') >= 5:
            score += 6
            reasons.append('低温敏感')

    phys_score = max(0, min(100, score))
    v_phys = phys_score / 100.0 if age_known else None

    closed_fields = _extract_profile_closed_med_fields(profile)
    layer3 = compute_layer3_vulnerability(
        v_phys=v_phys,
        medication_class_codes=closed_fields['medication_class_codes'],
        invalid_medication_selection=closed_fields.get('invalid_medication_selection', False),
        med_storage_env_code=closed_fields['med_storage_env_code'],
        med_supply_buffer_code=closed_fields['med_supply_buffer_code'],
        med_climate_review_code=closed_fields['med_climate_review_code'],
        season='all',
    )

    final_score = max(phys_score, int(round(layer3['V_i'] * 100.0))) if age_known else None
    if layer3['med_input_needs_review']:
        reasons.append('用药选项待核对')
    elif layer3['medication_combination'] in ('two_classes_selected', 'three_classes_selected'):
        reasons.append('所选药物类别待核对')
    elif age_known and final_score != phys_score:
        reasons.append('天气敏感用药关注')
    if any(a['code'].startswith(('SUPPLY_', 'STORAGE_')) for a in layer3['static_med_prep_alerts']):
        reasons.append('药物储运或余药待核查')

    if final_score is None:
        level = 'unknown'
        label = '待完善'
    elif final_score >= 70:
        level = 'high'
        label = '高风险'
    elif final_score >= 40:
        level = 'medium'
        label = '中风险'
    else:
        level = 'low'
        label = '低风险'

    return {
        'score': final_score,
        'level': level,
        'label': label,
        'reasons': list(dict.fromkeys(reasons)),
        'med_profile_status': layer3['med_profile_status'],
        'medication_class_codes': closed_fields['medication_class_codes'],
        'static_med_prep_alerts': layer3['static_med_prep_alerts'],
        'deduplicated_risk_tags': deduped_tags,
        'layer3_vulnerability': layer3,
    }


def compute_profile_completion(member, profile):
    """计算档案完善度"""
    fields = []
    fields.append(bool(member.relation))
    fields.append(bool(member.age))
    fields.append(bool(member.gender))
    fields.append(bool(safe_json_loads(member.chronic_diseases, [])))
    if profile:
        closed_fields = _extract_profile_closed_med_fields(profile)
        fields.append(bool(profile.allergies))
        fields.append(bool(profile.medications) or bool(closed_fields['medication_class_codes']))
        metrics = safe_json_loads(profile.metrics, {})
        fields.append(bool(metrics))
        fields.append(bool(safe_json_loads(profile.risk_tags, [])))
        fields.append(bool(safe_json_loads(profile.weather_thresholds, {})))
        contact = safe_json_loads(profile.contact_prefs, {})
        fields.append(bool(contact))
    total = len(fields)
    filled = sum(1 for f in fields if f)
    percent = int(round((filled / total) * 100)) if total else 0
    return {'filled': filled, 'total': total, 'percent': percent}


def profile_to_context(profile):
    """将成员画像整理为模板可用数据"""
    if not profile:
        return {
            'allergies': '',
            'medications': '',
            'metrics': {},
            'risk_tags': [],
            'weather_thresholds': {},
            'contact_prefs': {},
            'privacy_level': 'family',
            'share_with_doctor': False,
            'share_with_community': False,
            'alert_enabled': True,
            'quiet_hours': '',
            'medication_class_codes': [],
            'med_storage_env_code': '',
            'med_supply_buffer_code': '',
            'med_climate_review_code': '',
            'indoor_cooling_code': '',
            'indoor_heating_code': '',
        }
    closed_fields = _extract_profile_closed_med_fields(profile)
    return {
        'allergies': profile.allergies or '',
        'medications': profile.medications or '',
        'metrics': safe_json_loads(profile.metrics, {}),
        'risk_tags': safe_json_loads(profile.risk_tags, []),
        'weather_thresholds': safe_json_loads(profile.weather_thresholds, {}),
        'contact_prefs': safe_json_loads(profile.contact_prefs, {}),
        'privacy_level': profile.privacy_level or 'family',
        'share_with_doctor': bool(profile.share_with_doctor),
        'share_with_community': bool(profile.share_with_community),
        'alert_enabled': True if profile.alert_enabled is None else bool(profile.alert_enabled),
        'quiet_hours': profile.quiet_hours or '',
        'medication_class_codes': closed_fields['medication_class_codes'],
        'med_storage_env_code': closed_fields['med_storage_env_code'] or '',
        'med_supply_buffer_code': closed_fields['med_supply_buffer_code'] or '',
        'med_climate_review_code': closed_fields['med_climate_review_code'] or '',
        'indoor_cooling_code': closed_fields['indoor_cooling_code'] or '',
        'indoor_heating_code': closed_fields['indoor_heating_code'] or '',
    }

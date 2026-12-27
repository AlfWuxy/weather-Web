# -*- coding: utf-8 -*-
"""Health profile helpers."""
import logging
import operator
import re
from collections.abc import Mapping
from functools import cached_property

from utils.parsers import (
    parse_int,
    parse_float,
    parse_finite_number,
    safe_json_loads,
    compact_dict,
    json_or_none
)
from utils.validators import sanitize_input

logger = logging.getLogger(__name__)

_WEATHER_TRIGGER_RULES = {
    'high_temp': ('temperature', operator.ge, '高温≥{}°C'),
    'low_temp': ('temperature', operator.le, '低温≤{}°C'),
    'high_humidity': ('humidity', operator.ge, '高湿度≥{}%'),
    'high_aqi': ('aqi', operator.ge, 'AQI≥{}'),
}


def _valid_weather_thresholds(source, prefix=''):
    """按展示顺序给出已知阈值的原值和比较数值。"""
    if isinstance(source, (str, bytes, bytearray)):
        source = safe_json_loads(source, {})
    if not isinstance(source, Mapping):
        return
    for key in _WEATHER_TRIGGER_RULES:
        raw = source.get(prefix + key)
        number = parse_finite_number(raw)
        if number is not None:
            yield key, raw, number


def numeric_weather_thresholds(source, *, prefix=''):
    """表单持久化与风险评分使用有限数值。"""
    return {key: number for key, _, number in _valid_weather_thresholds(source, prefix)}


def read_weather_thresholds(stored):
    """页面沿用有效阈值原有的数字格式。"""
    return {key: raw for key, raw, _ in _valid_weather_thresholds(stored)}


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


def _build_member_profile_form_payload(form):
    """构建家庭成员画像字段"""
    allergies = sanitize_input(form.get('allergies'), max_length=200)
    medications = sanitize_input(form.get('medications'), max_length=200)
    risk_tags = [sanitize_input(t, max_length=50) for t in form.getlist('risk_tags') if t]
    risk_tags = list(dict.fromkeys([t for t in risk_tags if t]))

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
        'weather_thresholds': json_or_none(numeric_weather_thresholds(form, prefix='threshold_')),
        'contact_prefs': json_or_none(contact_prefs),
        'privacy_level': sanitize_input(form.get('privacy_level'), max_length=20) or 'family',
        'share_with_doctor': form.get('share_with_doctor') == 'on',
        'share_with_community': form.get('share_with_community') == 'on',
        'alert_enabled': form.get('alert_enabled') == 'on',
        'quiet_hours': sanitize_input(form.get('quiet_hours'), max_length=20)
    }


def _weather_trigger_reasons(thresholds, weather):
    if not weather:
        return []
    reasons = []
    observations = {}
    for key, raw, threshold in thresholds:
        field, meets_threshold, reason = _WEATHER_TRIGGER_RULES[key]
        if field not in observations:
            observations[field] = parse_finite_number(getattr(weather, field, None))
        observed = observations[field]
        if observed is not None and meets_threshold(observed, threshold):
            reasons.append(reason.format(raw))
    return reasons


def reminder_triggered(reminder, weather):
    """判断用药提醒是否触发，并合并原因。"""
    thresholds = _valid_weather_thresholds(getattr(reminder, 'weather_triggers', None))
    reasons = _weather_trigger_reasons(thresholds, weather)
    return bool(reasons), '、'.join(reasons) or None


def member_weather_triggered(profile, weather):
    """按展示顺序返回成员天气提醒。"""
    thresholds = _valid_weather_thresholds(getattr(profile, 'weather_thresholds', None))
    return _weather_trigger_reasons(thresholds, weather)


class _ProfileFields:
    """一次成员评估共用的已解析字段，单独算风险时无需读取联系人。"""

    def __init__(self, profile):
        self.profile = profile
        self.metrics = safe_json_loads(profile.metrics, {}) if profile else {}
        self.risk_tags = safe_json_loads(profile.risk_tags, []) if profile else []
        self.thresholds = tuple(_valid_weather_thresholds(profile.weather_thresholds)) if profile else ()

    @cached_property
    def contact_prefs(self):
        return safe_json_loads(self.profile.contact_prefs, {}) if self.profile else {}

    @property
    def alert_enabled(self):
        return not self.profile or self.profile.alert_enabled is None or bool(self.profile.alert_enabled)

    def as_context(self):
        profile = self.profile
        return {
            'allergies': (profile.allergies or '') if profile else '',
            'medications': (profile.medications or '') if profile else '',
            'metrics': self.metrics,
            'risk_tags': self.risk_tags,
            'weather_thresholds': {key: raw for key, raw, _ in self.thresholds},
            'contact_prefs': self.contact_prefs,
            'privacy_level': (profile.privacy_level or 'family') if profile else 'family',
            'share_with_doctor': bool(profile and profile.share_with_doctor),
            'share_with_community': bool(profile and profile.share_with_community),
            'alert_enabled': self.alert_enabled,
            'quiet_hours': (profile.quiet_hours or '') if profile else '',
        }


def compute_member_risk(member, profile):
    """按原有 Python 接口单独计算风险。"""
    return _member_risk(member, safe_json_loads(member.chronic_diseases, []), _ProfileFields(profile))


def _member_risk(member, diseases, fields):
    """按登记年龄、疾病、指标和阈值估算成员风险。"""
    score = 15
    reasons = []

    age = member.age or 0
    if age >= 80:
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

    if diseases:
        score += min(30, 8 * len(diseases))
        reasons.append('慢性病')

    if fields.risk_tags:
        score += min(20, 5 * len(fields.risk_tags))
        reasons.append('风险标签')

    metrics = fields.metrics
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
            logger.debug("Invalid blood pressure format: %s", type(exc).__name__)

    blood_sugar = metrics.get('blood_sugar')
    if blood_sugar is not None:
        try:
            if float(blood_sugar) >= 7.0:
                score += 10
                reasons.append('血糖偏高')
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid blood sugar format: %s", type(exc).__name__)

    heart_rate = metrics.get('heart_rate')
    if heart_rate is not None:
        try:
            if int(heart_rate) >= 100:
                score += 8
                reasons.append('心率偏快')
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid heart rate format: %s", type(exc).__name__)

    for key, _, threshold in fields.thresholds:
        if key == 'high_temp' and threshold <= 32:
            score += 6
            reasons.append('高温敏感')
        elif key == 'low_temp' and threshold >= 5:
            score += 6
            reasons.append('低温敏感')

    score = max(0, min(100, score))
    if score >= 70:
        level = 'high'
        label = '高风险'
    elif score >= 40:
        level = 'medium'
        label = '中风险'
    else:
        level = 'low'
        label = '低风险'

    return {
        'score': score,
        'level': level,
        'label': label,
        'reasons': list(dict.fromkeys(reasons))
    }


def _profile_completion(member, diseases, fields):
    profile = fields.profile
    checks = [member.relation, member.age, member.gender, diseases]
    if profile:
        checks.extend((profile.allergies, profile.medications, fields.metrics, fields.risk_tags,
                       fields.thresholds, fields.contact_prefs))
    total = len(checks)
    filled = sum(bool(value) for value in checks)
    return {'filled': filled, 'total': total, 'percent': round(100 * filled / total)}


def compute_profile_completion(member, profile):
    """按原有 Python 接口单独计算完善度。"""
    return _profile_completion(member, safe_json_loads(member.chronic_diseases, []), _ProfileFields(profile))


def profile_to_context(profile):
    """将成员画像整理为详情或编辑表单所需的数据。"""
    return _ProfileFields(profile).as_context()


def assess_family_member(member, profile, weather, *, include_profile=False):
    """同一份登记数据用于评分、完善度和天气提示，详情另取本人画像。"""
    diseases = safe_json_loads(member.chronic_diseases, [])
    fields = _ProfileFields(profile)
    result = {
        'chronic_diseases': diseases,
        'risk': _member_risk(member, diseases, fields),
        'completion': _profile_completion(member, diseases, fields),
        'alerts': _weather_trigger_reasons(fields.thresholds, weather) if fields.alert_enabled else [],
    }
    if include_profile:
        result['profile'] = fields.as_context()
    return result

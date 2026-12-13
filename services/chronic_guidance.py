"""慢病工具页与两个接口共享的输入核对、独立行动清单及人群曲线展示边界。"""
import logging
import math

from core.constants import DEFAULT_CITY_LABEL
from core.heat_inputs import LOCAL, parse_stamp
from core.time_utils import utcnow
from services.emergency_triage import screening_safety_gate

logger = logging.getLogger(__name__)

CHRONIC_FORM_LABELS = {
    'hypertension': '高血压',
    'diabetes': '糖尿病',
    'chd': '冠心病',
    'copd': '慢性阻塞性肺病',
}

ADHERENCE = ('', 'strict', 'loose', 'none', 'not_applicable')
DISEASES = frozenset(CHRONIC_FORM_LABELS.values()) | {
    'COPD', '慢阻肺', '慢性呼吸道疾病', '关节炎', '脑卒中', '肾病', '哮喘', '慢性支气管炎',
}
HOLD = {
    'location_unknown': '请在个人设置核对地点，再查看天气。',
    'weather_unavailable': '天气正在更新，暂时无法核对实况。请稍后再试。',
    'age_unknown': '请在个人设置核对年龄，暂时无法确认历史人群范围。',
    'age_conflict': '所填年龄和本人资料不一致，请先核对。',
    'age_out_of_scope': '历史曲线只覆盖 60 岁及以上人群，本页只列照护安排。',
    'outside_profile_range': '实况气温超出历史曲线覆盖的范围，暂不提供人群参考。',
    'model_unavailable': '暂时没有可核对的历史人群曲线。请按清单安排今天的照护。',
    'unverified_outcome': '暂时没有可核对的历史人群曲线。现有就诊统计口径与目标人群尚未对齐。',
}


def aligned_reference(result):
    """只展示各病种共用的原始人群曲线。个人倍率、问卷加分和服务文案不出页。"""
    if not isinstance(result, dict) or result.get('status') != 'ok':
        return None
    rows = result.get('disease_risks')
    if not isinstance(rows, dict) or not rows:
        return None
    scenarios = set()
    for row in rows.values():
        if not isinstance(row, dict) or row.get('dlnm_calculation_branch') != 'trained_model':
            return None
        scope = row.get('outcome_scope')
        raw = row.get('raw_dlnm_rr')
        if (scope not in ('cases_60plus', 'cases_60plus_dedup')
                or row.get('is_cases_60plus_aligned') is not True
                or type(raw) not in (int, float) or not 0 < raw < math.inf):
            return None
        scenarios.add((scope, raw))
    if len(scenarios) != 1:
        return None
    scope, raw = scenarios.pop()
    return {
        'value': f'{raw:.2f}' if raw >= .01 else f'{raw:.2g}',
        'outcome_scope': scope, 'relative_value': raw, 'individual_adjustment': False,
        'basis': 'observed_temperature_scenario',
        'note': '本次实况只作情景值，无法代替全天平均气温或判断个人病情。',
        'population': '60 岁及以上去重就诊记录' if scope == 'cases_60plus_dedup' else '60 岁及以上就诊记录',
    }


def parse_vitals(form_state):
    """可选输入仅校验数字格式与可收范围，空白和越界必须分开。"""
    from core.heat_inputs import measurement

    vitals = {}
    for key, lo, hi in (('sbp', 60, 260), ('fbg', 2, 30)):
        raw = form_state.get(key, '')
        if raw == '':
            continue
        value = measurement(raw, lo, hi)
        if value is None:
            return None
        vitals[key] = value
    return vitals


def _actions(form_state, vitals, data):
    """只用本页闭码与已核验的天气生成准备清单。曲线的可用性不影响这些条目。"""
    from core.heat_inputs import heat_notice, outdoor_notices, verified_air

    items = []
    if form_state['symptom_level'] == 'mild':
        items.append('今天已有轻微不适。出门前请先联系家人，如持续或加重，请及时就医。')
    if vitals:
        items.append('近 7 天的自测值不能说明现在的情况。请核对测量时间和单位，明显超出医生给你的范围时请尽快联系医生。')
    if form_state['adherence'] in ('loose', 'none'):
        items.append('漏服或中断用药时，请带上药盒或药单，尽快问医生或药师下一步怎么做。')
    if data:
        notice = heat_notice(data)
        if notice:
            items.append(notice)
        items.extend(outdoor_notices(data).values())
        if verified_air(data) and float(data['aqi']) > 100:
            items.append('户外空气质量需要留意。出发前请查看当地空气质量提示，核对是否要缩短户外活动。')
        if not items and data.get('temperature') is not None:
            items.append('实况只反映观测时刻。请在出门前核对往返时段的预报，和家人约好联系时间。')
    if not data or data.get('temperature') is None:
        items.append('出门前请另查当地天气和预警，和家人确认往返时间及接送安排。')
    if form_state['adherence'] != 'not_applicable':
        items.append('如需取药，请先核对余药、药房开放时间及往返安排。不要自行停药或调整剂量。')
    return items


def _read_weather(fetch, location):
    """位置只作本人核对，取数固定使用县级公共参考点。可用日预报与缺实况分别处理。"""
    from services.reference_weather import validated_reference_weather
    from services.warning_service import reference_location

    if not reference_location(location):
        return {}, 'location_unknown'
    try:
        data, _ = fetch(DEFAULT_CITY_LABEL)
        now = utcnow()
        checked = validated_reference_weather(data, now)
        stamp = parse_stamp(checked.get('observed_at'))
        if stamp is None or stamp.astimezone(LOCAL).date() != now.astimezone(LOCAL).date():
            if checked:
                checked.update(temperature=None, observed_at=None, humidity=None, wind_speed=None,
                               wind_speed_ms=None, aqi=None, pm25=None, air_quality_available=False,
                               air_observed_at=None)
            return checked, 'weather_unavailable'
        if checked.get('temperature') is not None:
            return checked, None
    except Exception:
        logger.warning('慢病工具天气资料暂不可用，保留独立照护提示')
    return {}, 'weather_unavailable'


def _public_weather(data):
    """白名单投影，排除来源中的任意附加字段、具体位置及内部标记。"""
    observed = data.get('temperature') is not None
    air = observed and data.get('air_quality_available') is True
    daily = data.get('temperature_max') is not None

    def stamp(key):
        parsed = parse_stamp(data.get(key))
        return parsed.isoformat() if parsed else None

    return {
        'location': DEFAULT_CITY_LABEL if data else None,
        'data_source': data.get('data_source', data.get('source')),
        'temperature': data.get('temperature'), 'observed_at': stamp('observed_at') if observed else None,
        'humidity': data.get('humidity'), 'temperature_min': data.get('temperature_min'),
        'temperature_max': data.get('temperature_max'),
        'temperature_range_source': 'daily' if daily else None,
        'temperature_range_date': data.get('temperature_range_date') if daily else None,
        'temperature_range_updated_at': stamp('temperature_range_updated_at') if daily else None,
        'aqi': data.get('aqi') if air else None, 'pm25': data.get('pm25') if air else None,
        'air_quality_available': air, 'air_observed_at': stamp('air_observed_at') if air else None,
        'air_quality_mode': 'observed' if air else 'unavailable',
        'aqi_standard': 'cn-mee' if air else None,
    }


def _curve(model_factory, profile, weather):
    """不透传模型对象。仅保留可解释且在范围内的人群统计量。"""
    try:
        model = model_factory()
        if profile is None:
            result = model.predict_population_risk({}, dict(weather))
        else:
            result = model.predict_individual_risk(profile, dict(weather))
        if isinstance(result, dict) and result.get('status') == 'ok':
            if profile is None:
                result = {'status': 'ok', 'disease_risks': {'all': result.get('curve_evidence')}}
            rows = result.get('disease_risks')
            if isinstance(rows, dict) and any(
                isinstance(row, dict) and row.get('outcome_scope') == 'elderly_cases_legacy'
                for row in rows.values()
            ):
                return None, 'unverified_outcome'
            reference = aligned_reference(result)
            return reference, None if reference else 'model_unavailable'
        if isinstance(result, dict) and result.get('reason') in ('outside_profile_range', 'unverified_outcome'):
            return None, result['reason']
    except Exception:
        logger.warning('慢病工具历史人群参考暂不可用，保留独立照护提示')
    return None, 'model_unavailable'


def build_guidance(*, location, state, vitals, profile, fetch, model_factory, age_conflict=False, gate=None):
    """群体入口不创建代表患者，个人入口不能用年龄不明的资料查曲线。"""
    population = profile is None
    reference = None
    if gate:
        reason, items, weather = gate['code'], gate['actions'], _public_weather({})
    else:
        data, reason = _read_weather(fetch, location)
        weather = _public_weather(data)
        items = _actions(state, vitals, data)
        if not reason and not population:
            age = profile.get('age')
            if age_conflict:
                reason = 'age_conflict'
            elif type(age) is not int or not 1 <= age <= 150:
                reason = 'age_unknown'
            elif age < 60:
                reason = 'age_out_of_scope'
        if not reason:
            reference, reason = _curve(model_factory, profile, weather)

    result = {
        'status': 'ok' if reference else 'unavailable', 'reason': reason,
        'reference_available': reference is not None, 'individual_score_available': False,
        'scope': 'population_temperature_scenario', 'individual_adjustment': False,
        'population_reference': reference, 'weather': weather,
        'message': gate['title'] if gate else HOLD.get(reason),
        'recommendations': [
            {'advice': text, 'category': '优先求助' if gate else '照护准备',
             'priority': 'urgent' if gate else 'medium'}
            for text in items
        ],
        'safety_gate': gate,
    }
    if population:
        result.update(stratified_risks={}, high_risk_groups=[], overall_summary={
            'highest_risk_group': None, 'highest_rr': None, 'high_risk_count': None,
        })
    else:
        # 旧端仍可读取熟悉的字段，但不再将群体曲线解释为个人 RR、概率或疾病分级。
        result.update(
            overall_risk={'rr': None, 'score': None, 'level': 'unavailable', 'color': 'secondary'},
            disease_risks={}, alert=None, air_quality_excluded=not weather['air_quality_available'],
        )
    return result


def api_guidance(*, data, user, population, fetch, model_factory):
    """校验旧版与 v1 兼容字段。客户端天气永不进入计算，不能指定另一个人。"""
    if not isinstance(data, dict):
        return None
    gate = screening_safety_gate(data)
    state = {'symptom_level': data.get('symptom_level', ''), 'adherence': data.get('adherence', '')}
    common = {'fetch': fetch, 'model_factory': model_factory, 'state': state}
    if gate:
        return build_guidance(**common, gate=gate, profile=None if population else {}, location=None, vitals={})
    allowed = {'weather', 'city', 'symptom_level'}
    if not population:
        allowed.update({'age', 'gender', 'disease', 'chronic_diseases', 'adherence', 'sbp', 'fbg'})
    if (set(data).difference(allowed) or state['symptom_level'] not in ('', 'none', 'mild')
            or state['adherence'] not in ADHERENCE):
        return None
    location = DEFAULT_CITY_LABEL if population else user.community
    if 'city' in data and data['city'] not in (DEFAULT_CITY_LABEL, '都昌', location):
        return None
    if population:
        return build_guidance(**common, profile=None, location=location, vitals={})

    # 只收本人明确填写的闭合选项，不回传个人档案，也不把空列表替换成历史记录。
    diseases = data.get('chronic_diseases', [])
    if (not isinstance(diseases, list) or len(diseases) > len(DISEASES)
            or any(not isinstance(key, str) or key not in DISEASES for key in diseases)
            or len(set(diseases)) != len(diseases)):
        return None
    if 'disease' in data:
        if 'chronic_diseases' in data or not isinstance(data['disease'], str) or data['disease'] not in CHRONIC_FORM_LABELS:
            return None
        diseases = [CHRONIC_FORM_LABELS[data['disease']]]
    vitals = parse_vitals(data)
    if vitals is None or data.get('gender') not in (None, '', '男', '女', '未知', 'male', 'female'):
        return None
    age = data.get('age', user.age)
    if type(age) is str and 1 <= len(age) <= 3 and age.isascii() and age.isdecimal():
        age = int(age)
    if 'age' in data and age is not None and (type(age) is not int or not 1 <= age <= 150):
        return None
    profile = {'age': age, 'chronic_diseases': diseases, 'vitals': vitals}
    return build_guidance(
        **common, profile=profile, location=location, vitals=vitals,
        age_conflict=user.age is not None and age is not None and user.age != age,
    )


def chronic_api_response(*, population, fetch):
    """两个版本均使用相同的登录、气象与输出边界。症状优先于格式错误。"""
    import json
    from flask import current_app, jsonify, request
    from flask_login import current_user
    from werkzeug.datastructures import MultiDict
    from services.chronic_risk_service import get_chronic_service

    try:
        # 默认 JSON 解析器只留最后一个同名键，可能吞掉先前提交的严重不适。
        fields = json.loads(request.get_data(), object_pairs_hook=MultiDict) if request.is_json else None
    except (ValueError, TypeError, RecursionError):
        fields = None
    data = None
    if isinstance(fields, MultiDict):
        # 兼容本人筛查嵌套格式。任一处有明显不适，优先给出求助信息。
        screenings = fields.getlist('screening')
        levels = fields.getlist('symptom_level')
        for nested in screenings:
            if isinstance(nested, MultiDict):
                levels.extend(nested.getlist('symptom_level'))
        gate = screening_safety_gate({
            'symptom_level': [level for entry in levels for level in (entry if isinstance(entry, list) else [entry])],
        })
        if gate:
            data = {'symptom_level': 'severe' if gate['code'] == 'symptom_severe' else 'moderate'}
        elif all(len(values) == 1 for _, values in fields.lists()):
            data = fields.to_dict(flat=True)
            if screenings:
                nested = data.pop('screening')
                if (not isinstance(nested, MultiDict) or set(nested) != {'symptom_level'}
                        or len(levels) != 1):
                    data = None
                else:
                    data['symptom_level'] = levels[0]
    result = api_guidance(
        data=data, user=current_user, population=population, fetch=fetch, model_factory=get_chronic_service,
    )
    if result is None:
        response = jsonify(success=False, error='invalid_payload', message='请核对本人选项及数值格式。')
        response.status_code = 400
    else:
        if current_app.config.get('FEATURE_EXPLAIN_OUTPUT'):
            result['explain'] = {
                'actions': [item['advice'] for item in result['recommendations']],
                'reasons': [result['message']] if result['message'] else [],
                'disclaimer': '历史人群资料不能用于判断个人病情。',
            }
        response = jsonify(success=True, result=result)
    response.cache_control.no_store = True
    return response

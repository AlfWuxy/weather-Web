"""个人自评输入检查与不依赖打分的当天安排。"""

from core.constants import CHRONIC_OPTIONS, DEFAULT_CITY_LABEL
from core.heat_inputs import (
    LOCAL, checked_weather, heat_notice, measurement, observed_temperature, outdoor_notices, parse_stamp, trusted,
)
from core.time_utils import utcnow
from services.assessment_inputs import check_screening
from utils.parsers import safe_json_loads


# 已有资料表单和旧表单的封闭选项。自由文本不能进入个人计算。
DISEASES = frozenset(CHRONIC_OPTIONS) | {'慢性呼吸道疾病', '慢性支气管炎'}


def checked_profile(data):
    if not isinstance(data, dict):
        return None
    age = data.get('age')
    gender = data.get('gender')
    community = data.get('community')
    flag = data.get('has_chronic_disease')
    diseases = data.get('chronic_diseases')
    if isinstance(diseases, str):
        diseases = safe_json_loads(diseases, None)
        if diseases is None:
            return None
    # 现有资料表单在明确未勾选时存空值。
    if diseases is None and flag is False:
        diseases = []
    if (type(age) is not int or not 1 <= age <= 150
            or gender not in ('男', '女', '男性', '女性', '其他')
            or not isinstance(community, str) or not 1 <= len(community.strip()) <= 100
            or type(flag) is not bool or not isinstance(diseases, list) or bool(diseases) != flag
            or any(not isinstance(item, str) or item not in DISEASES for item in diseases)
            or len(set(diseases)) != len(diseases)):
        return None
    return {
        'age': age, 'gender': {'男性': '男', '女性': '女'}.get(gender, gender),
        'community': community.strip(), 'has_chronic_disease': flag,
        'chronic_diseases': list(diseases),
    }


def reference_weather(raw):
    """只用都昌县参考点，避免个人位置被当作气象站坐标。"""
    if not trusted(raw) or raw.get('location') != DEFAULT_CITY_LABEL:
        return None
    from services.weather_service import WeatherService

    if raw.get('weather_point_hash') != WeatherService().weather_point_hash(DEFAULT_CITY_LABEL):
        return None
    return raw


def personal_inputs(data, at=None):
    clean = checked_weather(reference_weather(data), at=at)
    if clean is None:
        return None, 'weather'
    if not clean['air_quality_available']:
        return None, 'air'
    if clean['wind_speed'] is None:
        return None, 'wind'
    # 仅构建实际使用的字段，排除旧请求附带的热浪天数及无日期温度列表。
    fields = (
        'temperature', 'temperature_min', 'temperature_max', 'humidity', 'wind_speed',
        'wind_speed_unit', 'data_source', 'source', 'observed_at', 'temperature_range_date',
        'temperature_range_source', 'temperature_range_updated_at', 'air_quality_available',
        'aqi', 'aqi_standard', 'air_observed_at', 'location', 'weather_point_hash',
    )
    item = {key: clean[key] for key in fields if key in clean}
    condition = clean.get('weather_condition')
    item['weather_condition'] = condition[:40] if isinstance(condition, str) else ''
    return item, None


def partial_guidance(answers, data, at=None):
    """不合成分数。只返回可以单独核验的参考点信息和闭合选项对应的行动。"""
    result = check_screening(answers)
    if result.status != 'complete':
        return None
    now = at or utcnow()
    weather = reference_weather(data)
    alerts = []
    temperature = observed_temperature(weather, now)
    if temperature is not None:
        stamp = parse_stamp(weather['observed_at']).astimezone(LOCAL)
        alerts.append(f'实况 {stamp:%m月%d日 %H:%M}，气温 {temperature:g}°C')
    signal = heat_notice(weather, now)
    if signal:
        if signal.startswith('实况 '):
            alerts.clear()
        alerts.append(signal)
    alerts.extend(outdoor_notices(weather, now).values())
    a = result.answers
    advice = []
    if a['symptom_level'] == 'mild':
        advice.append('有不适，先停下手头的事，告诉家人并及时联系医生。')
    if a['outdoor_exposure'] == 'high' or signal:
        if signal:
            advice.append('去程和回程都尽量避开最热时段，提前找好凉快的休息处。')
        else:
            advice.append('在外时间长，先看去程和回程的天气和预警，安排中途休息。')
    if a['medication_adherence'] in ('poor', 'partial'):
        advice.append('漏服后先问医生或药师怎样处理，不自行加量或停药。')
    if a['hydration'] == 'poor':
        advice.append('按平时医嘱安排饮水。有饮水限制时，先向医生确认。')
    if a['sleep_quality'] == 'poor':
        advice.append('没睡好，给行程留出休息时间，必要时请家人陪同。')
    if not advice:
        advice.append('出发前先核对当地预警和回程天气，和家人约好联系时间。')
    return {'signals': alerts, 'advice': advice}


def complete_assessment(result):
    """写记录与创建通知前再次核对状态、分数和档位。切点两侧允许显示舍入。"""
    if not isinstance(result, dict) or result.get('status') != 'complete':
        return False
    score = result.get('risk_score')
    if type(score) not in (int, float) or measurement(score, 0, 100) is None:
        return False
    return any(
        result.get('risk_level') == label and low <= score <= high
        for low, high, label in ((0, 40, '低风险'), (40, 70, '中风险'), (70, 100, '高风险'))
    )

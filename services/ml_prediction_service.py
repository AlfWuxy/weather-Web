"""已结束日的就诊类别构成。与实时天气提醒、个人发病及机构总量预测隔离。"""

from dataclasses import dataclass
from datetime import date, datetime
import math

import numpy as np
from flask import current_app, has_app_context

from core.heat_inputs import (
    LOCAL, daily_extremes, heat_notice, measurement, observed_temperature,
    outdoor_notices, parse_stamp, wind_speed_ms,
)
from core.time_utils import utcnow
from core.weather_evidence import point_hash


ML_SERVICE_ROLE = 'exploratory_visit_category_distribution'
ML_DISCLAIMER = '仅比较已就诊记录中的类别构成，不能推算个人患病概率，不替代医师诊断。'
SUNSHINE_UNIT_HINT = '模型末列按秒输入。调用时可明确提供日照秒数或小时数。'

# 与 train_multiclass_model.py 的列序、编码及 feature_config.json 的 13 类对齐。
# 固定标签表避免返回其他任务的类别、外部自由文本或内部路径。
FEATURES = (
    '年龄数值', '性别编码', '月份', '季节', '年龄段', '星期', '小时',
    'tmean', 'tmin', 'tmax', 'feels_like', 'humidity', 'wind_speed', 'precipitation', 'sunshine_hours',
)
CATEGORIES = (
    '上呼吸道疾病', '下肢皮肤感染', '急性支气管炎', '慢性胃炎', '慢性胃窦炎', '支气管炎',
    '泌尿系结石', '泌尿系统疾患', '痛风石', '肺气肿', '胃肠炎', '阻塞性肺气肿', '高血压',
)
AGE_BANDS = ('0–17岁', '18–39岁', '40–59岁', '60–79岁', '80岁及以上')
_GENDER = {'男': 1, '男性': 1, '女': 0, '女性': 0}
_DAY_FIELDS = {
    'tmean', 'tmin', 'tmax', 'feels_like', 'humidity', 'wind_speed', 'precipitation',
    'temperature_unit', 'wind_speed_unit', 'precipitation_unit', 'humidity_unit',
}
_SUNSHINE_FIELDS = {'sunshine_duration_seconds', 'sunshine_duration_hours'}


@dataclass(frozen=True)
class ReviewedVisitModel:
    """仅由服务端完成来源、文件和标签审查后注入，页面不读取或反序列化模型文件。"""
    predictor: object
    scaler: object
    label_encoder: object
    feature_names: tuple
    role: str
    trained_through: date
    verified: bool


@dataclass(frozen=True)
class VisitDay:
    """与训练同口径的完整日汇总及选定的就诊小时。当前温度不能代替日均温。"""
    day: date
    hour: int
    available_at: datetime
    weather_point_hash: str
    source: str
    values: dict
    verified: bool


@dataclass(frozen=True)
class ResidentMix:
    """常住人口分层汇总。每项为整岁、性别编码、人数，不接受病例数或假设占比。"""
    community: str
    scope: str
    as_of: date
    available_at: datetime
    population: int
    strata: tuple
    verified: bool


def _configured_point():
    if not has_app_context():
        return None
    return point_hash(current_app.config.get('QWEATHER_CANONICAL_LOCATION')
                      or current_app.config.get('DEFAULT_LOCATION'))


def get_ml_service():
    """按应用取得已核验的内存对象。无全局缓存，撤回授权后下一请求立即生效。"""
    extensions = current_app.extensions if has_app_context() else {}
    return MLPredictionService(
        model=extensions.get('visit_category_model'),
        day=extensions.get('visit_category_day'),
        expected_point=_configured_point(),
        resident_reader=extensions.get('visit_category_strata'),
    )


def weather_reference(data, at=None):
    """与研究任务分开。只保留同一公共点各自通过校验的即时及预报字段。"""
    at = utcnow() if at is None else parse_stamp(at)
    digest = _configured_point()
    if (not digest or not at or not isinstance(data, dict) or data.get('weather_point_hash') != digest
            or data.get('is_mock') is not False):
        return None
    temp = observed_temperature(data, at)
    low, high = daily_extremes(data, at)
    notice = heat_notice(data, at)
    if temp is None and low is None and not notice:
        return None
    stamp = parse_stamp(data.get('observed_at')) if temp is not None else None
    return {
        'source': data.get('data_source', data.get('source')),
        'temperature': temp,
        'time': stamp.astimezone(LOCAL).strftime('%m月%d日 %H:%M') if stamp else None,
        'wind_ms': wind_speed_ms(data) if stamp else None, 'low': low, 'high': high,
        'notices': [s for s in (notice, *outdoor_notices(data, at).values()) if s],
    }


def current_weather_reference(loader):
    """旧页面和两个 API 使用同一个县级来源，服务异常只影响天气块。"""
    from core.constants import DEFAULT_CITY_LABEL
    try:
        data, _ = loader(DEFAULT_CITY_LABEL)
        return weather_reference(data)
    except Exception:
        return None


def sunshine_seconds(fields, *, allow_legacy=False):
    """日照必须给出明确单位。空值保留为空；无效值或两种明确单位矛盾时拒绝。"""
    if not isinstance(fields, dict):
        raise ValueError('sunshine_payload')
    values = []
    keys = [('sunshine_duration_seconds', 1), ('sunshine_duration_hours', 3600)]
    if allow_legacy and not any(fields.get(k) is not None for k, _ in keys):
        keys.append(('sunshine_hours', 3600))
    for key, multiplier in keys:
        if fields.get(key) is not None:
            number = measurement(fields[key], 0, 86400 / multiplier)
            if number is None:
                raise ValueError('sunshine_range')
            values.append(number * multiplier)
    if len(values) == 2 and not math.isclose(*values, rel_tol=0.0, abs_tol=1e-6):
        raise ValueError('sunshine_conflict')
    return values[0] if values else None


def _age_band(age):
    return sum(age >= threshold for threshold in (18, 40, 60, 80))


def _check(condition):
    if not condition:
        raise ValueError('unverified_visit_reference')


def _day_vector(day, point, model, at):
    _check(type(day) is VisitDay and day.verified is True and point and day.weather_point_hash == point)
    _check(day.source in ('Open-Meteo', 'QWeather'))
    _check(type(day.day) is date and type(day.hour) is int and 0 <= day.hour <= 23)
    available = parse_stamp(day.available_at)
    _check(available and available <= at and model.trained_through < day.day < available.astimezone(LOCAL).date())
    raw = day.values
    _check(type(raw) is dict and _DAY_FIELDS <= set(raw) <= _DAY_FIELDS | _SUNSHINE_FIELDS)
    _check(raw['temperature_unit'] == '°C' and raw['humidity_unit'] == '%' and raw['precipitation_unit'] == 'mm')
    _check(raw['wind_speed_unit'] in ('km/h', 'm/s'))
    weather = (
        measurement(raw['tmean']), measurement(raw['tmin']), measurement(raw['tmax']),
        measurement(raw['feels_like'], -110, 100), measurement(raw['humidity'], 0, 100),
        wind_speed_ms(raw), measurement(raw['precipitation'], 0, 2000), sunshine_seconds(raw),
    )
    _check(None not in weather and weather[1] <= weather[0] <= weather[2])
    return weather


def _model_order(model):
    """验证类别编码集合并保留估计器自己的输出顺序，不能默认第 i 列就是标签 i。"""
    _check(type(model) is ReviewedVisitModel and model.verified is True and model.role == ML_SERVICE_ROLE)
    _check(type(model.trained_through) is date and model.feature_names == FEATURES)
    _check(tuple(model.label_encoder.classes_) == CATEGORIES)
    _check(callable(model.predictor.predict_proba) and callable(model.scaler.transform))
    for step in (model.scaler, model.predictor):
        _check(step.n_features_in_ == len(FEATURES))
        _check(tuple(getattr(step, 'feature_names_in_', FEATURES)) == FEATURES)
    order = _numeric_array(model.predictor.classes_)
    _check(order.dtype.kind in 'iu' and np.array_equal(np.sort(order), np.arange(len(CATEGORIES))))
    return np.argsort(order)


def _numeric_array(raw):
    # 数字和布尔值混排时，直接转数组会把真假值悄悄改成 1 或 0。
    if not isinstance(raw, np.ndarray):
        _check(not any(isinstance(v, (bool, np.bool_)) for v in np.asarray(raw, dtype=object).flat))
    return np.asarray(raw)


def _matrix(raw, shape):
    array = _numeric_array(raw)
    _check(array.shape == shape and array.dtype.kind in 'iuf' and np.isfinite(array).all())
    return array.astype(float)


def _user_stratum(profile):
    _check(type(profile) is dict and set(profile) == {'age', 'gender'})
    age = measurement(profile['age'], 0, 120)
    gender = profile['gender']
    _check(age is not None and age.is_integer() and type(gender) is str and gender in _GENDER)
    return int(age), _GENDER[gender], 1


def _population(mix, community, day, at):
    _check(type(mix) is ResidentMix and mix.verified is True and mix.scope == 'residents')
    _check(mix.community == community and type(mix.as_of) is date and mix.as_of <= day)
    stamp = parse_stamp(mix.available_at)
    _check(stamp and stamp <= at and mix.as_of <= stamp.astimezone(LOCAL).date())
    _check(type(mix.population) is int and 0 < mix.population < 2**53)
    _check(type(mix.strata) is tuple and 0 < len(mix.strata) <= 242)
    total, seen = 0, set()
    for row in mix.strata:
        _check(type(row) is tuple and len(row) == 3 and all(type(x) is int for x in row))
        age, gender, n = row
        _check(0 <= age <= 120 and gender in (0, 1) and n > 0 and (age, gender) not in seen)
        total += n
        seen.add((age, gender))
    _check(total == mix.population)
    return mix.strata


class MLPredictionService:
    """研究对照只展示类别构成，不生成个人风险等级、病种建议或相对风险。"""

    def __init__(self, *, model=None, day=None, expected_point=None, resident_reader=None):
        self.model = model
        self.day = day
        self.point = expected_point
        self.reader = resident_reader

    @staticmethod
    def _unavailable(reason='reference_unavailable'):
        return {
            'success': False, 'status': 'unavailable', 'reason': reason,
            'service_role': ML_SERVICE_ROLE, 'disclaimer': ML_DISCLAIMER,
            'error': '缺少可核验的历史对照条件，暂不显示类别构成。', 'predictions': [],
        }

    def get_model_status(self):
        loaded = ready = False
        try:
            _model_order(self.model)
            loaded = True
            _day_vector(self.day, self.point, self.model, utcnow())
            ready = True
        except Exception:
            # 对外只报告可用性，不返回模型路径、内部字段或异常原文。
            pass
        return {
            'model_loaded': loaded, 'loaded': loaded, 'reference_available': ready,
            'service_role': ML_SERVICE_ROLE, 'disclaimer': ML_DISCLAIMER,
            'model_type': 'multiclass' if loaded else None,
            'sunshine_unit_note': SUNSHINE_UNIT_HINT,
            'reference_date': self.day.day.isoformat() if ready else None,
            'reference_hour': self.day.hour if ready else None,
        }

    def predict_disease_risk(self, user_info, weather_info=None):
        """保留旧入口名。禁止把调用方提交的天气或实况当作完整历史日。"""
        if weather_info is not None:
            return self._unavailable('daily_reference_required')
        try:
            stratum = _user_stratum(user_info)
        except (ValueError, TypeError):
            return self._unavailable('profile_incomplete')
        return self._distribution((stratum,))

    def predict_community_risk(self, community, weather_info=None):
        """只接受已授权的目录项和服务端人口分层。单一老人占比无法还原年龄、性别构成。"""
        if not self.get_model_status()['reference_available']:
            return self._unavailable()
        if (weather_info is not None or type(community) is not str or not community.strip()
                or not callable(self.reader)):
            return self._unavailable('population_unavailable')
        try:
            mix = self.reader(community, self.day.day)
            strata = _population(mix, community, self.day.day, utcnow())
        except Exception:
            return self._unavailable('population_unavailable')
        return self._distribution(strata, community=True)

    def _distribution(self, strata, *, community=False):
        try:
            order = _model_order(self.model)
            weather = _day_vector(self.day, self.point, self.model, utcnow())
            day = self.day.day
            # 月份、季节、星期和就诊小时以对照日为准，与网页打开时间无关。
            features = np.asarray([
                [age, gender, day.month, day.month % 12 // 3, _age_band(age), day.weekday(),
                 self.day.hour, *weather] for age, gender, _ in strata
            ], dtype=float)
            scaled = _matrix(self.model.scaler.transform(features), features.shape)
            rows = _matrix(self.model.predictor.predict_proba(scaled), (len(strata), len(CATEGORIES)))[:, order]
            _check(np.all((0 <= rows) & (rows <= 1)))
            _check(np.allclose(rows.sum(axis=1), 1.0, rtol=0.0, atol=1e-6))
            # 所有分层均须完整。不再按天气二次放大，也不会把坏行归一为均匀分布。
            counts = np.asarray([n for _, _, n in strata], dtype=float)
            weights = counts / counts.sum()
            values = weights @ rows
            _check(abs(math.fsum(values) - 1.0) <= 1e-6)
        except Exception:
            return self._unavailable()

        result = {
            'success': True, 'status': 'ok', 'service_role': ML_SERVICE_ROLE,
            'disclaimer': ML_DISCLAIMER, 'reference_date': day.isoformat(), 'reference_hour': self.day.hour,
            'source': self.day.source, 'reference_kind': 'historical_visit_mix',
            'predictions': [
                {'disease': CATEGORIES[i], 'probability': float(values[i])}
                for i in np.argsort(-values, kind='stable')
            ],
            'probability_sum': float(math.fsum(values)),
        }
        if community:
            result['age_weight_sum'] = float(math.fsum(weights))
            # 仅用于已授权的统计复核，网页接口不输出各层人数或构成。
            result['age_group_weights'] = {
                label: math.fsum(w for w, (age, _, _) in zip(weights, strata) if _age_band(age) == index)
                for index, label in enumerate(AGE_BANDS)
            }
        return result

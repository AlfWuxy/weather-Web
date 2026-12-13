"""气象参考、家庭行动和单一机构日负荷分开计算。每条结果保留各自的时间与证据。"""
from __future__ import annotations

from datetime import date, timedelta
import logging

from flask import current_app, has_request_context
from flask_login import current_user

from core import clinic_counts as counts
from core.heat_inputs import COLD_DAY_C, HOT_DAY_C, LOCAL, measurement, wind_speed_ms
from core.normalization import compute_layer1_weather_hazard
from core.time_utils import today_local
from services.clinic_projection import ClinicRegistry, DESCRIPTIVE_LIMIT, POINT_SHA256, Schedule, unavailable
from services.clinic_protocol import matches_code
from services.forecast_batches import ReviewClock, heat_comparison, verified_week_time

logger = logging.getLogger(__name__)
DEFAULT_CLAIM_CEILING = (
    '行动卡依据公共点的日预报，不能代表家门口的实况。门诊模型仅供授权复核，'
    '不用于个人患病判断，也不替代官方预警。'
)
AIR_NOTE = '七日预报不带未来空气质量。当前空气读数只供当时参考。'


def is_clinic_reviewer():
    return (
        has_request_context()
        and current_app.config.get('CLINIC_PROJECTION_ENABLED') is True
        and current_user.is_authenticated and getattr(current_user, 'role', None) == 'admin'
    )


def _withdraw_clinic_results(forecasts, reason):
    for row in forecasts:
        row['visits'] = unavailable(reason)
        row['probability_high_visits'] = None


def verify_week_review(forecasts, summary, review_clock):
    """排班核验与天气时效各自判断。同一批复核不能混用两个决策时段。"""
    if not review_clock.changed:
        return
    _withdraw_clinic_results(forecasts, 'review_clock_changed')
    summary.update(clinical_available=False, clinical_days=0, total_expected_visits=None,
                   review_crossed=True)


def forecast_weather_tier(value):
    """服务与页面共用未经四舍五入的 0 至 1 天气分。"""
    return 'unknown' if value is None else 'high' if value >= .70 else 'mid' if value >= .45 else 'low'


def _signals(low, high, rain, *, total_mm=None, example=False):
    """分别标出当天可能影响行程的条件，综合分不能遮盖单项。"""
    results = []
    if high is not None and high >= HOT_DAY_C:
        results.append(dict(code='heat', text=f'{"给定气温" if example else "预报最高"} {high:g}°C'))
    if low is not None and low <= COLD_DAY_C:
        results.append(dict(code='cold', text=f'{"给定气温" if example else "预报最低"} {low:g}°C'))
    if total_mm is not None and total_mm > 0:
        results.append(dict(code='rain', text=f'预报降水 {total_mm:g} 毫米'))
    elif rain is not None and rain >= 50:
        results.append(dict(code='rain', text=f'逐小时降水概率最高 {rain:g}%'))
    return results


def weather_signals(entry):
    """先核验单位和口径。日降水毫米数和小时概率的最大值在界面上分别解释。"""
    total = (measurement(entry.get('precipitation_mm'), 0, 2000)
             if entry.get('data_source') == 'QWeather' and entry.get('precipitation_unit') == 'mm' else None)
    rain = (measurement(entry.get('precip_probability'), 0, 100)
            if entry.get('data_source') == 'Open-Meteo'
            and entry.get('precip_probability_unit') == '%'
            and entry.get('precip_probability_kind') == 'hourly_max' else None)
    low, high = measurement(entry.get('temperature_min')), measurement(entry.get('temperature_max'))
    return _signals(low, high, rain, total_mm=total), total, rain


def role_cards(forecasts):
    """按日期提示要核对的行动，避免把门诊准备线当成个人出门禁令。"""
    by = {key: [] for key in ('heat', 'cold', 'rain')}
    for row in forecasts:
        for item in row['signals']:
            by[item['code']].append(row['date'][5:].replace('-', '/'))
    people = []
    suggestions = (
        ('heat', '较热的日子', '先看去程和回程的逐时体感，避开较热的一段。提前找好等车时能纳凉的地方。'),
        ('cold', '较冷的日子', '出门前核对逐时气温和风速，安排好保暖和接送。'),
        ('rain', '需要核对降水的日子', '分别查看去程和回程是否下雨，出发前确认路况。'),
    )
    for key, name, action in suggestions:
        if by[key]:
            people.append(dict(title=name, action=action, period='、'.join(by[key])))
    if not people:
        people.append(dict(title='出发前再看一次', action='核对当天预警和两段行程的逐时预报，再决定几点去、几点回。'))
    return {
        'resident': people,
        'caregiver': [dict(title='约好回家时间', action='先确认谁接送、几点到家。若天气改变，约好由谁再联系。')],
        'doctor': [dict(title='核对到诊安排', action='先确认当天值班、取药和交通安排，再核对有无需要改期的复诊。')],
        'community': [dict(title='核实可用资源', action='确认休息点开放时间、接送车辆和联络人。未获回应的家庭单独复核。')],
    }


class ForecastService:
    def __init__(self, calibration_path=None):
        # 每个实例只核对公开的计算约定，不读取病历、原始表或预装病例参数。
        self._protocol_path = calibration_path
        self.protocol_matches = matches_code(calibration_path)
        self.calibration_status = 'development' if self.protocol_matches else 'unavailable'
        self.claim_ceiling = DEFAULT_CLAIM_CEILING

    @staticmethod
    def _safe_float(value, default=None):
        return measurement(value, -1e7, 1e7) if value is not None else default

    def _normalize_forecast_entry(self, entry):
        """零值有效，不插补温度。手动数值只供情景试算。"""
        if type(entry) in (int, float):
            if measurement(entry) is None:
                raise ValueError('forecast temperature must be finite and in range')
            entry = {'temperature': entry}
        if not isinstance(entry, dict):
            raise ValueError('forecast entry must be a number or a mapping')
        low = measurement(entry.get('temperature_min'))
        high = measurement(entry.get('temperature_max'))
        t = None
        for key in ('temperature_ensemble_p50', 'temperature_ensemble_mean', 'temperature_mean', 'temperature'):
            t = measurement(entry.get(key))
            if t is not None:
                break
        # 日预报采用高低温中点。旧报文中不带口径的均值不能改变该输入。
        if None not in (low, high) and low <= high:
            t = (high + low) / 2
        if None not in (t, low, high) and not low <= t <= high:
            t = None
        _, total, rain = weather_signals(entry)
        return dict(
            temp=t, temp_min=low, temp_max=high, temp_available=t is not None,
            temperature_p50=measurement(entry.get('temperature_ensemble_p50')),
            humidity=measurement(entry.get('humidity'), 0, 100),
            wind_speed=wind_speed_ms(entry),
            precip_probability=rain, precipitation_mm=total,
            is_mock=entry.get('is_mock', False) is not False or entry.get('is_demo', False) is not False,
            source=entry.get('data_source'),
        )

    def _composite_exposure_risk(
        self, temperature, temp_min, humidity, pm25=None, aqi=None, *, temp_max=None,
        wind_speed=None, prev_tmin=None, prev_tmax=None, is_forecast=True,
        air_quality_available=False, is_mock=False,
    ):
        """只合成同一天可用的气象资料。不同小时的气温与湿度不拼成热指数。"""
        use_air = not is_forecast and air_quality_available is True
        layer = compute_layer1_weather_hazard(
            temp_c=temperature, tmax_c=temp_max, tmin_c=temp_min,
            rh_pct=humidity, wind_ms=wind_speed, prev_tmin_c=prev_tmin, prev_tmax_c=prev_tmax,
            is_forecast=is_forecast, is_mock=is_mock, air_quality_available=use_air,
            pm25=pm25 if use_air else None, aqi=aqi if use_air else None,
        )
        score = layer['hazard_score_100']
        raw = layer.get('components') or {}
        synergy = 100 * layer.get('synergy_bonus', 0)
        mode = layer['air_quality_mode']
        value = layer.get('H_t')
        level = {'unknown': '未知', 'high': '高', 'mid': '中', 'low': '低'}[forecast_weather_tier(value)]

        def used(value, source):
            return dict(used_value=value, imputed=False, source=source if value is not None else 'unavailable')

        display = {'heat': 'heat', 'cold': 'cold', 'night': 'hot_night',
                   'air': 'pm25', 'variability': 'variability'}
        return {
            'status': layer['status'], 'reason': layer.get('reason'),
            'level': level, 'score': score, 'final_score': score, 'H_t': layer.get('H_t'),
            'pre_clip_score': round(100 * layer['before_cap'], 2) if raw else None,
            'synergy_bonus': round(synergy, 2), 'air_quality_mode': mode, 'pm25_source': mode,
            'pm25_proxy': pm25 if mode == 'observed' else None,
            'normalized_components': raw,
            'components': {v: round(100 * raw[k], 2) if k in raw else None for k, v in display.items()},
            'inputs': {
                'temperature': used(temperature, 'daily_midpoint' if is_forecast else 'observed'),
                'temp_min': used(temp_min, 'daily'), 'temp_max': used(temp_max, 'daily'),
                'humidity': used(None if is_forecast else humidity, 'observed'),
                'wind_speed': used(None if is_forecast else wind_speed, 'observed'),
                'pm25': dict(used(pm25 if mode == 'observed' else None, mode),
                             aqi_used=aqi if mode == 'observed' else None),
            },
        }

    def forecast_clinic_day(self, target, lead, *, as_of=None, replay=None, archive_clock=None, review_clock=None):
        """实际加载的服务和离线回测都从这里进入同一套估计与阈值。"""
        if not self.protocol_matches or not matches_code(self._protocol_path):
            return unavailable('protocol_mismatch')
        if type(target) is not date or type(lead) is not int or not 0 <= lead <= 6:
            return unavailable('invalid_day')
        if replay is not None:
            if (has_request_context() or review_clock is not None or type(replay) is not Schedule
                    or ("simulation" if archive_clock is None else archive_clock)
                    != ("simulation" if replay.replay else "received")
                    or replay.panel.lead != lead or as_of is None):
                return unavailable('wrong_replay_scope')
            return replay.forecast(target, as_of=as_of)
        if archive_clock is not None or not is_clinic_reviewer() or as_of is not None:
            return unavailable('review_only')
        # 服务端时钟决定原日，避免午夜后把昨天仍在 24 小时预估窗内的结果标成今天。
        clock = review_clock if type(review_clock) is ReviewClock else ReviewClock()
        at = clock.read()
        if clock.changed or at is None or target != at.astimezone(LOCAL).date() + timedelta(days=lead):
            return unavailable('review_clock_changed')
        registry = current_app.extensions.get('clinic_projection_v3')
        result = self._registered_day(target, lead, registry, verified_at=at)
        if (not is_clinic_reviewer() or registry is not current_app.extensions.get('clinic_projection_v3')
                or not matches_code(self._protocol_path)):
            return unavailable('review_context_changed')
        clock.read()
        return unavailable('review_clock_changed') if clock.changed else result

    @staticmethod
    def _registered_day(target, lead, registry, *, verified_at=None):
        """单日与整周共用实收路径。整周只传入内部核验时刻，不能用请求里的时间。"""
        if (not is_clinic_reviewer() or type(registry) is not ClinicRegistry
                or registry is not current_app.extensions.get('clinic_projection_v3')
                or registry.point_sha256 != POINT_SHA256):
            return unavailable('no_verified_registry')
        try:
            return registry.forecast(target, lead, as_of=verified_at)
        except (ValueError, ArithmeticError, RuntimeError):
            return unavailable('decision_or_model_unavailable')

    def predict_daily_visits(self, temperature=None, lag_temps=None, month=None, dow=None, *, target=None):
        """旧端提供的气温或滞后列表不能代替机构日历，仍保留独立温度核对。"""
        if temperature is None and target is not None:
            return self.forecast_clinic_day(target, 0)
        t = measurement(temperature)
        if t is None:
            raise ValueError('temperature must be finite and in range')
        return dict(unavailable('temperature_only'), scenario=True,
                    signals=_signals(t, t, None, example=True), temperature=t)

    def generate_7day_forecast(self, forecast_temps, start_date=None, context=None):
        """核验日期、来源、更新时间后按当地自然日处理，支持显式温度情景对照。"""
        if not isinstance(forecast_temps, (list, tuple)) or len(forecast_temps) != 7:
            raise ValueError('seven entries required')
        first = today_local() if start_date is None else start_date
        if type(first) is not date:
            raise ValueError('invalid start date')
        rows = list(forecast_temps)
        forecasts = []
        values = [self._normalize_forecast_entry(d) for d in rows]
        if any(row['is_mock'] or not row['temp_available'] for row in values):
            raise ValueError('finite non-demo weather required')
        scenario = all(type(d) in (float, int) for d in rows)
        context = context if isinstance(context, dict) else {}
        meta = context.get('forecast_meta')
        code = context.get('reference_code')
        reviewer = (not scenario and code is None and context.get('clinic_review') is True
                    and is_clinic_reviewer())
        clock = context.get('review_clock') if reviewer else None
        if reviewer and type(clock) is not ReviewClock:
            clock = ReviewClock()
        if not scenario:
            if first != today_local():
                raise ValueError('unverified weather batch')
            verified_at = verified_week_time(rows, meta, first, code, review_clock=clock)
        # 背景升温始终另列。不开启时不增加外部请求，对照异常也不扣减当天信号。
        heat = (heat_comparison(rows, meta, first, review_clock=clock)
                if not scenario and code is None and context.get('include_history') is True else [])
        # 七个提前期共享同一组已登记的汇总，禁止逐天重读时钟后拼出半份结果。
        registry = current_app.extensions.get('clinic_projection_v3') if reviewer else None
        protocol_ok = reviewer and self.protocol_matches and matches_code(self._protocol_path)
        for i, item in enumerate(values):
            day = first + timedelta(days=i)
            prev = values[i-1] if i else {}
            low, high, t = item['temp_min'], item['temp_max'], item['temp']
            if scenario:
                comp = {'status': 'scenario', 'score': None, 'final_score': None, 'level': '未知',
                        'air_quality_mode': 'unavailable_forecast'}
                signals = _signals(t, t, None, example=True)
            else:
                comp = self._composite_exposure_risk(
                    temperature=t, temp_min=low, temp_max=high, humidity=None,
                    prev_tmin=prev.get('temp_min'), prev_tmax=prev.get('temp_max'),
                )
                signals = _signals(low, high, item['precip_probability'], total_mm=item['precipitation_mm'])
            if reviewer:
                visits = (self._registered_day(day, i, registry, verified_at=verified_at)
                          if protocol_ok else unavailable('protocol_mismatch'))
            else:
                visits = unavailable('temperature_only' if scenario else 'point_out_of_scope' if code else 'review_only')
            heat_item = heat[i] if len(heat) == 7 and heat[i].get('date') == day.isoformat() else None
            forecasts.append({
                'date': day.isoformat(), 'day_of_week': '周' + '一二三四五六日'[day.weekday()],
                'lead_day': i, 'horizon_day': f'H{i}', 'source': 'scenario' if scenario else meta['source'],
                'temperature': {'corrected': t, 'raw': t, 'low': low, 'high': high, 'correction_applied': False},
                'signals': signals, 'scenario': scenario,
                'precipitation_mm': item['precipitation_mm'], 'hourly_probability_max': item['precip_probability'], 'composite_exposure': comp,
                'risk_level': comp['level'], 'risk_score': comp['score'], 'heat_history': heat_item,
                'visits': visits, 'probability_high_visits': visits['probability_high_visits'],
                'calibration_status': self.calibration_status, 'claim_ceiling': self.claim_ceiling,
                'lag_source': 'previous_forecast_day' if i and not scenario else 'unavailable',
                'sys_prep_tier': None, 'sys_prep_score': None,
                # 兼容旧端的字段名。预报本身不等于官方预警，也没有经过核验的情景分布。
                'cap_semantics': None, 'scenarios': {},
            })

        # 计算中若撤销或更换机构汇总，先前已经算出的几天也不能继续显示。
        if reviewer and (not is_clinic_reviewer() or registry is not current_app.extensions.get('clinic_projection_v3')
                         or (protocol_ok and not matches_code(self._protocol_path))):
            _withdraw_clinic_results(forecasts, 'review_context_changed')
        projected = [r for r in forecasts if r['visits']['status'] == 'review_only']
        high = [r['date'] for r in forecasts if r['risk_level'] == '高']
        ready = [r['date'] for r in forecasts if r['signals']]
        total = sum(r['visits']['raw_point_estimate'] for r in projected) if len(projected) == 7 else None
        valid = all(r['risk_score'] is not None for r in forecasts)
        summary = {
            'forecast_period': {'start': forecasts[0]['date'], 'end': forecasts[-1]['date']},
            'scenario': scenario, 'calibration_status': self.calibration_status,
            'clinical_available': bool(projected), 'clinical_days': len(projected),
            'clinical_scope': DESCRIPTIVE_LIMIT if reviewer else None,
            'total_expected_visits': round(total, 2) if total is not None else None,
            'overall_risk': 'unavailable', 'weather_available': not scenario,
            'high_risk_days': len(high) if valid else None, 'weather_attention_dates': ready,
            'air_quality_note': AIR_NOTE, 'claim_ceiling': self.claim_ceiling,
            'role_action_cards': role_cards(forecasts) if not scenario else {},
            'recommendations': [], 'sys_prep_tier': None,
            'scenario_totals': {}, 'probability_products': {},
        }
        if not scenario:
            verified_week_time(rows, meta, first, code, review_clock=clock)
            if reviewer:
                verify_week_review(forecasts, summary, clock)
        return forecasts, summary

    def get_service_status(self):
        return {
            'model': counts.VERSION, 'protocol_matches': self.protocol_matches,
            'calibration_status': self.calibration_status, 'automatic_actions': False,
            'visit_threshold_p90': None, 'weather_history_days': None,
        }


def get_forecast_service():
    """无用户状态的实例，只读计算约定。"""
    return ForecastService()

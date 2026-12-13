# -*- coding: utf-8 -*-
"""User dashboard routes."""
import json
import logging
import math
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from flask import after_this_request, current_app, has_request_context, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import or_

from core.extensions import db
from core.guest import is_guest_user
from core.health_profiles import reminder_triggered
from core.heat_inputs import (
    LOCAL, daily_extremes, heat_notice, heat_ready, measurement,
    outdoor_notices, parse_stamp,
)
from core.time_utils import date_to_utc_start, ensure_utc_aware, today_local, utc_to_local_date, utcnow
from core.weather import (
    canonical_weather_location,
    ensure_user_location_valid,
    get_consecutive_hot_days,
    get_user_location_value,
    get_openmeteo_forecast_with_cache,
    get_qweather_forecast_with_cache,
    get_weather_with_cache,
    is_air_quality_available,
    is_demo_mode,
    is_heat_action_weather_ready,
    is_live_observational_weather,
    is_qweather_production_ready,
    normalize_weather_observed_at,
    weather_source_label as get_weather_source_label,
    resolve_weather_city_label
)
from core.db_models import (
    FamilyMember,
    FamilyMemberProfile,
    MedicationReminder,
    Notification,
    WeatherAlert,
    WeatherData
)
from services import warning_service
from services.reference_weather import validated_reference_weather
from services.forecast_batches import checked_batch, configured_point, obtain_week
from services.forecast_revision import at_weather_read
from services.family_revision import DailyReview, weather_expiry
from services.heat_action_service import HeatActionService
from services.weather_alerts import parse_alert_time, safe_public_text
from services.forecast_cards import build_forecast_cards
from services.forecast_service import get_forecast_service, role_cards
from utils.parsers import safe_json_loads

from ._common import HEAT_RISK_LABELS, _action_plan, build_staggered_outdoor_window

logger = logging.getLogger(__name__)

def _clamp(value, lower=0.0, upper=1.0):
    return max(lower, min(upper, value))


def _lerp(start, end, amount):
    return start + (end - start) * amount


def _dashboard_hero_theme(temperature):
    """按当天温度线性生成首页首屏橙色主题。"""
    try:
        temp = float(temperature)
    except (TypeError, ValueError):
        temp = None

    effective_temp = temp if temp is not None else 22.0
    intensity = _clamp((effective_temp - 8.0) / 27.0)

    hue = round(_lerp(34, 22, intensity))
    primary_sat = round(_lerp(56, 82, intensity))
    primary_light = round(_lerp(84, 61, intensity))
    secondary_sat = round(_lerp(62, 78, intensity))
    secondary_light = round(_lerp(91, 70, intensity))
    soft_sat = round(_lerp(72, 82, intensity))
    soft_light = round(_lerp(97, 82, intensity))

    hot_hero = intensity >= 0.62
    readable_text = '#FFFFFF' if hot_hero else 'var(--yl-ink)'
    readable_muted = 'rgba(255, 255, 255, .84)' if hot_hero else 'var(--yl-ink-soft)'
    panel_bg = 'rgba(255, 255, 255, .20)' if hot_hero else 'rgba(255, 255, 255, .62)'
    panel_border = 'rgba(255, 255, 255, .30)' if hot_hero else 'rgba(255, 255, 255, .72)'
    label_bg = 'rgba(255, 255, 255, .18)' if hot_hero else 'rgba(255, 255, 255, .66)'
    score_color = '#FFFFFF' if hot_hero else 'var(--yl-risk-mid)'

    css_vars = {
        'primary': f'hsl({hue}, {primary_sat}%, {primary_light}%)',
        'secondary': f'hsl({hue + 6}, {secondary_sat}%, {secondary_light}%)',
        'soft': f'hsl({hue + 11}, {soft_sat}%, {soft_light}%)',
        'ring': 'rgba(255, 255, 255, .20)' if hot_hero else 'rgba(238, 126, 45, .18)',
        'text': readable_text,
        'muted': readable_muted,
        'label-color': readable_text if hot_hero else 'var(--yl-orange-600)',
        'chip-bg': label_bg,
        'panel-bg': panel_bg,
        'panel-border': panel_border,
        'score': score_color,
        'score-low': score_color if hot_hero else 'var(--yl-success)',
        'score-mid': score_color if hot_hero else 'var(--yl-risk-mid)',
        'score-high': score_color if hot_hero else 'var(--yl-risk-high)',
        'shadow-alpha': f'{_lerp(0.05, 0.14, intensity):.3f}',
    }
    style = '; '.join(f'--yl-hero-{name}: {value}' for name, value in css_vars.items()) + ';'
    return {
        'temperature': temp,
        'effective_temperature': effective_temp,
        'intensity': round(intensity, 3),
        'style': style,
    }


def _dashboard_alert_card(alert, now=None):
    """历史投递表只提供当天站内提醒，无法证明官方预警仍有效。"""
    if (alert.is_official or alert.source != 'AppThreshold' or alert.alert_type == 'help_requested'
            or not alert.alert_date or any(value and not safe_public_text(value) for value in (
                alert.alert_type, alert.alert_level, alert.location, alert.description))):
        return None
    stamp = ensure_utc_aware(alert.alert_date)
    local_date = utc_to_local_date(stamp)
    now = ensure_utc_aware(now or utcnow())
    if (stamp > now or local_date != utc_to_local_date(now)
            or (alert.starts_at and ensure_utc_aware(alert.starts_at) > now)
            or (alert.ends_at and ensure_utc_aware(alert.ends_at) <= now)):
        return None
    level = _application_alert_level(alert.alert_level)
    return {
        'alert_type': _application_alert_level(alert.alert_type),
        'alert_level': level,
        'alert_date_local': local_date.isoformat(),
        'location': alert.location or '地点未标注',
        'description': alert.description,
        'is_high': level.lower() in {'high', 'severe', 'red'} or any(
            marker in level for marker in ('高', '严重', '红', '橙')
        ),
        'is_official': False,
        'kind_label': '应用天气提醒',
        'source_label': '应用阈值规则',
        'validity_label': '生成于 ' + stamp.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M'),
    }


def _dashboard_official_alerts(location):
    """完整转述每条预警的发布、有效、预计发生和失效时间。按北京当地时间展示。"""
    if has_request_context():
        @after_this_request
        def _never_reuse_alert_html(response):
            response.headers['Cache-Control'] = 'private, no-store'
            return response

    snapshot = warning_service.reference_snapshot(location, clock=utcnow)

    def local(value):
        stamp = parse_alert_time(value)
        return stamp.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S') if stamp else ''

    rows = []
    for row in snapshot['warnings'] + snapshot['changes']:
        rows.append(dict(row, issued=local(row['issued_time']), start=local(row['start_time']),
                         onset=local(row['onset_time']), end=local(row['end_time'])))
    priority = {'active': 0, 'upcoming': 1, 'cancelled': 2}
    rows.sort(key=lambda item: (priority[item['phase']], item['urgency'] != 'Immediate', item['start_time']))
    return dict(snapshot, rows=rows, checked=local(snapshot['checked_at']), expires=local(snapshot['expires_at']))


def _application_alert_level(value):
    """应用规则只使用提醒语义，禁止伪装成官方颜色预警。"""
    level = str(value or '天气提醒').strip() or '天气提醒'
    return level.replace('预警', '提醒')[:20]


def _get_or_create_application_alert(weather_service, location, weather_data, alert_locations):
    """持久化应用推导提醒；不与官方预警互相去重。"""
    alert = weather_service.generate_weather_alert(location, weather_data)
    if not alert:
        return None
    now = utcnow()
    alert_type = _application_alert_level(alert.get('alert_type'))
    alert_level = _application_alert_level(alert.get('alert_level'))
    recent = WeatherAlert.query.filter(
        WeatherAlert.location.in_(alert_locations),
        WeatherAlert.alert_type == alert_type,
        WeatherAlert.alert_level == alert_level,
        WeatherAlert.source == 'AppThreshold',
        WeatherAlert.is_official.is_(False),
        WeatherAlert.alert_date >= max(now - timedelta(hours=6), date_to_utc_start(utc_to_local_date(now))),
        WeatherAlert.alert_date <= now,
        or_(WeatherAlert.ends_at.is_(None), WeatherAlert.ends_at > now),
    ).order_by(WeatherAlert.alert_date.desc()).first()
    if recent:
        return recent
    record = WeatherAlert(
        alert_date=now,
        location=location,
        alert_type=alert_type,
        alert_level=alert_level,
        description=alert.get('description'),
        source='AppThreshold',
        is_official=False,
        starts_at=now,
        ends_at=None,
        affected_communities=json.dumps([location], ensure_ascii=False),
        disease_correlation=json.dumps({}, ensure_ascii=False),
    )
    db.session.add(record)
    db.session.commit()
    return record


def _dashboard_visible_alerts(alert_locations, now=None, limit=5):
    """首页记录只取当天站内天气提醒。排除旧版未核来源、求助记录和官方转述历史。"""
    now = ensure_utc_aware(now or utcnow())
    return WeatherAlert.query.filter(
        WeatherAlert.location.in_(alert_locations),
        WeatherAlert.is_official.is_(False),
        WeatherAlert.source == 'AppThreshold',
        WeatherAlert.alert_type != 'help_requested',
        WeatherAlert.alert_date >= date_to_utc_start(utc_to_local_date(now)),
        WeatherAlert.alert_date <= now,
        or_(WeatherAlert.starts_at.is_(None), WeatherAlert.starts_at <= now),
        or_(WeatherAlert.ends_at.is_(None), WeatherAlert.ends_at > now),
    ).order_by(WeatherAlert.alert_date.desc()).limit(limit).all()


def _parse_float(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _dashboard_weather_available(weather_data):
    """兼容旧调用：weather_available 只表示真实实况可展示。"""
    return is_live_observational_weather(weather_data)


def _parse_systolic(value):
    """从画像指标里提取收缩压，支持 138/82 或单个数字。"""
    if isinstance(value, str) and '/' in value:
        value = value.split('/', 1)[0]
    return _parse_float(value)


def _flat_metric_series(value, length=30):
    """没有历史序列时，仅用当前登记值形成定位线，避免伪造趋势。"""
    numeric = _parse_float(value)
    if numeric is None:
        return '[]'
    return json.dumps([round(numeric, 1)] * length)


def _dashboard_metric_cards(user_id):
    """构造首页健康指标动效卡，只使用家庭成员画像中的已登记数值。"""
    members = FamilyMember.query.filter_by(user_id=user_id).order_by(
        FamilyMember.created_at.desc()
    ).all()
    if not members:
        return []

    profiles = FamilyMemberProfile.query.filter(
        FamilyMemberProfile.member_id.in_([member.id for member in members])
    ).all()
    profile_map = {profile.member_id: profile for profile in profiles}
    cards = {}

    def add_card(key, member, value, display_value, band_min, band_max, label, unit, icon, color):
        if key in cards or value is None:
            return
        anomaly_idx = [29] if value < band_min or value > band_max else []
        cards[key] = {
            'label': label,
            'unit': unit,
            'icon': icon,
            'color': color,
            'member_name': member.name,
            'current_display': display_value,
            'values_json': _flat_metric_series(value),
            'band_min': band_min,
            'band_max': band_max,
            'anomalies_json': json.dumps(anomaly_idx),
        }

    for member in members:
        profile = profile_map.get(member.id)
        metrics = safe_json_loads(profile.metrics, {}) if profile and profile.metrics else {}
        if not isinstance(metrics, dict):
            continue

        sbp = _parse_systolic(metrics.get('blood_pressure'))
        if sbp is not None:
            raw_bp = metrics.get('blood_pressure')
            display = f"{raw_bp} mmHg" if raw_bp else f"{sbp:g} mmHg"
            add_card('sbp', member, sbp, display, 90, 135, '收缩压', 'mmHg', 'heart-pulse', '#C7472E')

        heart_rate = _parse_float(metrics.get('heart_rate'))
        if heart_rate is not None:
            add_card('heart_rate', member, heart_rate, f"{heart_rate:g} bpm", 60, 100, '心率', 'bpm', 'activity', '#E8A23C')

        blood_sugar = _parse_float(metrics.get('blood_sugar'))
        if blood_sugar is not None:
            add_card('blood_sugar', member, blood_sugar, f"{blood_sugar:g} mmol/L", 3.9, 6.1, '空腹血糖', 'mmol/L', 'droplet-half', '#4A89C4')

        if len(cards) == 3:
            break

    return [cards[key] for key in ('sbp', 'heart_rate', 'blood_sugar') if key in cards]


def _usable_forecast(location, start_date):
    """首页与七日页使用同一批次校验，不以缺少的天气描述否决气温。"""
    if start_date != today_local():
        return [], {}
    return obtain_week(location, get_qweather_forecast_with_cache, get_openmeteo_forecast_with_cache)


def _build_dashboard_forecast_bundle(location, start_date, current_weather=None):
    """天气卡和行动卡不依赖就诊模型。任一模型失败仍可保留独立核实过的七日天气。"""
    days, meta = _usable_forecast(location, start_date)
    if not days:
        return [], {}, None
    review = DailyReview(current_weather, (days, meta), configured_point(), utcnow(), allow_model=True)
    current_air = is_air_quality_available(current_weather or {})
    try:
        health, result = get_forecast_service().generate_7day_forecast(
            days, start_date=start_date, context={'forecast_meta': meta},
        )
        summary = result if isinstance(result, dict) else {}
        cards = build_forecast_cards(days, health, start_date)
    except Exception:
        logger.warning("首页七日估计暂不可用，仅显示已核验天气")
        summary = {}
        cards = build_forecast_cards(days, [], start_date)
    if not checked_batch(days, meta) or start_date != today_local():
        return [], {}, review
    for card, day in zip(cards, days):
        # 行动触发使用原始数值，不用展示后舍入到 35°C 或 5°C 的温度。
        card['source_low'], card['source_high'] = day['temperature_min'], day['temperature_max']
        card['has_future_aqi'] = False
        card['air_quality_note'] = ('当前 AQI 只作实况参考，未来逐日 AQI 暂缺。'
                                    if current_air else '未来逐日 AQI 暂缺。')
        card['update_time'] = meta['update_time']
        card['update_time_kind'] = meta['update_time_kind']
        card['expires_at'] = meta.get('expires_at')
    return cards, summary, review


def _review_dashboard(weather, cards, summary, review, now):
    """最终核对同一天的两套资料。过时首日和依赖它的次日温差不再计分。"""
    if not review:
        return weather, cards, summary
    decision = review.at(now)
    weather = review.weather(weather, decision, now)
    if decision.days != 7 or len(cards) != 7:
        return weather, [], {}
    if not (decision.superseded_first or decision.conflict):
        return weather, cards, summary
    # 不把另一批的气温写进旧七日序列。保留后六天独立信号和原先的时效限制。
    days, _ = review.forecast
    bare = build_forecast_cards(days, [], now.astimezone(LOCAL).date())
    if len(bare) != 7:
        return weather, [], {}
    for i in (0, 1):
        cards[i] = dict(cards[i], **bare[i])
    cards[0].update(
        source_low=None, source_high=None, temp_high='—', temp_low='—', signals=[],
        temperature_used=None, temp_min_used=None, temp_max_used=None,
        condition='同刻温度有冲突，请重查' if decision.conflict else '本批首日已订正，请看今日信息',
    )
    roles = role_cards([{'date': d['full_date'], 'signals': d['signals']} for d in cards[1:]])
    return weather, cards, {'role_action_cards': roles}


def _dashboard_forecast_days(location, start_date, current_weather=None):
    """兼容旧调用：返回首页 7 日预测卡片列表。"""
    cards, summary, review = _build_dashboard_forecast_bundle(
        location,
        start_date,
        current_weather=current_weather,
    )
    return _review_dashboard(current_weather or {}, cards, summary, review, utcnow())[1]


def _dashboard_notices(weather_data, forecast, now):
    """当天实况不足时仍可展示独立日预报和逐小时提示。各条消息明示来源和日期。"""
    entries = []

    def append(data, source, stamp_label):
        heat = heat_notice(data, at=now)
        other = outdoor_notices(data, at=now)
        for kind, text in (('高温', heat), ('低温', other.get('cold')), ('大风', other.get('wind'))):
            if text and not any(item['kind'] == kind for item in entries):
                if source == 'Open-Meteo':
                    text = text.replace('实况', '格点模型')
                entries.append({'kind': kind, 'text': text, 'source': source, 'stamp': stamp_label})

    daily_stamp = parse_stamp(weather_data.get('temperature_range_updated_at'))
    stamp_label = (f"日预报更新于 {daily_stamp.astimezone(LOCAL):%m月%d日 %H:%M}"
                   if daily_stamp and daily_extremes(weather_data, now)[0] is not None else '')
    source = get_weather_source_label(weather_data)
    if source == 'Open-Meteo':
        stamp_label = stamp_label.replace('更新于', '获取于')
    append(weather_data, source, stamp_label)
    if forecast and forecast.get('full_date') == now.astimezone(LOCAL).date().isoformat():
        stamp = parse_stamp(forecast.get('update_time'))
        if stamp:
            kind = '获取' if forecast['update_time_kind'] == 'retrieved' else '更新'
            append({
                'data_source': forecast['data_source'], 'is_forecast': True, 'is_mock': False,
                'temperature_range_source': 'daily', 'temperature_estimated': False,
                'temperature_range_date': forecast['full_date'], 'temperature_range_updated_at': stamp,
                'temperature_min': forecast.get('source_low'), 'temperature_max': forecast.get('source_high'),
            }, forecast['data_source'], f"日预报{kind}于 {stamp.astimezone(LOCAL):%m月%d日 %H:%M}")
    return entries


def _dashboard_actions(weather_data, weather_location):
    """即使评分失败也保留独立提示，缺失等级不能落入默认低风险。"""
    unavailable = None, '暂不可用', []
    if not is_heat_action_weather_ready(weather_data) or not heat_ready(weather_data):
        return unavailable
    try:
        consecutive = get_consecutive_hot_days(
            weather_location, today_max=weather_data.get('temperature_max'), weather_data=weather_data,
        )
    except Exception:
        db.session.rollback()
        consecutive = None
    try:
        result = HeatActionService().calculate_heat_risk(weather_data, consecutive_hot_days=consecutive)
        label = HEAT_RISK_LABELS.get(result.get('risk_level'))
        score = result.get('risk_score')
        if (not label or result.get('status') not in ('ok', 'degraded')
                or type(score) not in (float, int) or measurement(score, 0, 100) is None):
            return unavailable
        return result, label, _action_plan(label, weather_data=weather_data, heat_result=result)
    except Exception:
        logger.warning("首页天气行动分暂不可用")
        return unavailable


def _dashboard_expiry(weather, forecast, now):
    """家庭页、首页均按最早到期的独立资料限定显示。"""
    return weather_expiry(weather, now, forecast).isoformat()


def _store_dashboard_observation(today, weather_location, weather_data, air_quality_available, extreme_result):
    """仅记录可用的同日和风实况，不能用更早的观测覆盖新记录。"""
    persisted_weather = WeatherData.query.filter_by(
        date=today,
        location=weather_location,
    ).order_by(WeatherData.id.desc()).first()

    if (not persisted_weather or not persisted_weather.observed_at
            or ensure_utc_aware(persisted_weather.observed_at) <= parse_stamp(weather_data['observed_at'])):
        if not persisted_weather:
            persisted_weather = WeatherData(date=today, location=weather_location)
            db.session.add(persisted_weather)
        persisted_weather.temperature = weather_data.get('temperature')
        persisted_weather.temperature_max = weather_data.get('temperature_max')
        persisted_weather.temperature_min = weather_data.get('temperature_min')
        persisted_weather.humidity = weather_data.get('humidity')
        persisted_weather.pressure = weather_data.get('pressure')
        persisted_weather.weather_condition = weather_data.get('weather_condition')
        persisted_weather.wind_speed = weather_data.get('wind_speed')
        persisted_weather.pm25 = weather_data.get('pm25') if air_quality_available else None
        persisted_weather.aqi = weather_data.get('aqi') if air_quality_available else None
        persisted_weather.data_source = 'QWeather'
        observed_at = normalize_weather_observed_at(weather_data.get('observed_at'))
        persisted_weather.observed_at = datetime.fromisoformat(observed_at)
        air_observed_at = normalize_weather_observed_at(weather_data.get('air_observed_at'))
        persisted_weather.air_observed_at = (
            datetime.fromisoformat(air_observed_at)
            if air_observed_at is not None
            else None
        )
        persisted_weather.quality_version = 1
        persisted_weather.air_quality_available = air_quality_available
        persisted_weather.is_extreme = extreme_result['is_extreme']
        persisted_weather.extreme_type = '、'.join([c['type'] for c in extreme_result['conditions']]) if extreme_result['is_extreme'] else None
        db.session.commit()


def user_dashboard(force_elder=False):
    """用户仪表板"""
    elder_mode = force_elder or (
        request.args.get('mode') == 'elder'
        and current_app.config.get('FEATURE_ELDER_MODE')
    )
    is_guest = is_guest_user(current_user)
    demo_mode = is_demo_mode()
    family_view = False
    if elder_mode:
        from services.elder_actions import bind_elder_page, elder_page, help_snapshot
        elder_pair, elder_ref, elder_label, elder_choices = elder_page()
        # 多户未选、链接失效或已停用县点时，不能借用照护人位置。无绑定的普通浏览仍看账户所在地。
        family_view = bool(elder_choices or 'care' in request.args)

        @after_this_request
        def _private_elder_page(response):
            response.headers['Referrer-Policy'] = 'no-referrer'
            response.headers['Cache-Control'] = 'private, no-store'
            return response

    today = today_local()
    # 先保留原始受众范围，避免地点校正把一条未知地点查询变成默认县的官方预警。
    alert_location = warning_service.family_weather_location(elder_pair) if family_view else get_user_location_value()
    in_area = warning_service.reference_location(alert_location)
    user_location = ensure_user_location_valid() if in_area and not family_view else alert_location
    weather_location = canonical_weather_location(user_location) if in_area else None
    alert_locations = [user_location]
    if user_location in ('都昌', '都昌县'):
        alert_locations = ['都昌', '都昌县']
    weather_source_city = resolve_weather_city_label(user_location) if in_area else None
    raw = {}
    if in_area:
        try:
            raw, _ = get_weather_with_cache(user_location)
        except Exception:
            db.session.rollback()
            logger.warning("实况暂不可用，继续核对预报和官方预警")
    received = utcnow()
    raw = at_weather_read(raw, received) or {}
    weather_data = validated_reference_weather(raw, received)
    forecast_days, forecast_summary, review = [], {}, None
    if in_area:
        try:
            forecast_days, forecast_summary, review = _build_dashboard_forecast_bundle(
                user_location, today, weather_data,
            )
        except Exception:
            db.session.rollback()
            logger.warning("七日预报暂不可用，保留已核验的实况")
    # 预报和预警请求可能跨过午夜，不能沿用前一日的风险和落库日期。
    if family_view and not in_area:
        official_snapshot = warning_service.reference_snapshot(None, clock=utcnow) if elder_pair else None
    else:
        official_snapshot = _dashboard_official_alerts(alert_location)
    refreshed = utcnow()
    weather_data = validated_reference_weather(raw, refreshed)
    weather_data, forecast_days, forecast_summary = _review_dashboard(
        weather_data, forecast_days, forecast_summary, review, refreshed,
    )
    current_day = refreshed.astimezone(LOCAL).date()
    first_day = forecast_days[0] if forecast_days else {}
    stamp = parse_stamp(first_day.get('update_time'))
    expires = parse_stamp(first_day.get('expires_at'))
    if (today != current_day or not stamp or not timedelta(0) <= refreshed - stamp < timedelta(hours=12)
            or (expires and expires <= refreshed)):
        today = current_day
        forecast_days, forecast_summary = [], {}
    weather_is_mock = bool(isinstance(raw, dict) and raw.get('is_mock'))
    display_weather_available = _dashboard_weather_available(weather_data)
    air_quality_available = is_air_quality_available(weather_data)
    qweather_production_ready = is_qweather_production_ready(weather_data)
    weather_source_name = get_weather_source_label(weather_data)
    # 兼容旧模板：weather_available 仅代表可以展示实况，不代表可进入健康风险链。
    weather_available = display_weather_available

    from services.weather_service import WeatherService
    weather_service = WeatherService()
    if not qweather_production_ready:
        extreme_result = {'is_extreme': False, 'conditions': []}
    else:
        try:
            extreme_result = weather_service.identify_extreme_weather(weather_data)
        except Exception:
            logger.warning("天气提醒识别暂不可用")
            extreme_result = {'is_extreme': False, 'conditions': []}

    if qweather_production_ready:
        try:
            _store_dashboard_observation(today, weather_location, weather_data, air_quality_available, extreme_result)
        except Exception:
            db.session.rollback()
            logger.warning("天气记录未能保存，保留当前已核验资料")

    if display_weather_available:
        weather = SimpleNamespace(**weather_data)
        weather.is_extreme = bool(extreme_result.get('is_extreme')) if qweather_production_ready else False
        weather.extreme_type = (
            '、'.join([c['type'] for c in extreme_result.get('conditions', [])])
            if weather.is_extreme
            else None
        )
    else:
        weather = None

    heat_result, heat_risk_label, heat_actions = (
        _dashboard_actions(weather_data, weather_location) if in_area else (None, '暂不可用', [])
    )
    heat_action_weather_ready = heat_result is not None
    dashboard_hero_theme = _dashboard_hero_theme(
        getattr(weather, 'temperature', None) if display_weather_available else None
    )
    dashboard_metric_cards = [] if is_guest or elder_mode else _dashboard_metric_cards(current_user.id)
    family_members = []
    if not elder_mode and not is_guest and getattr(current_user, 'role', None) != 'community':
        family_members = FamilyMember.query.filter_by(user_id=current_user.id).order_by(
            FamilyMember.created_at.desc()
        ).limit(3).all()
    today_forecast = forecast_days[0] if forecast_days and isinstance(forecast_days[0], dict) else {}
    weather_notices = _dashboard_notices(weather_data, today_forecast, refreshed)
    weather_expiry = _dashboard_expiry(weather_data, today_forecast, refreshed)
    stamp = parse_stamp(weather_data.get('observed_at')) if display_weather_available else None
    weather_as_of = stamp.astimezone(LOCAL).strftime('%Y-%m-%d %H:%M') if stamp else None
    sunrise = today_forecast.get('sunrise')
    sunset = today_forecast.get('sunset')
    outdoor_window = (
        build_staggered_outdoor_window(
            weather_data if display_weather_available else None,
            sunrise=sunrise,
            sunset=sunset,
        )
        if (display_weather_available or sunrise or sunset)
        else None
    )
    role_action_cards = (
        forecast_summary.get('role_action_cards')
        if isinstance(forecast_summary, dict)
        else {}
    )
    air_quality_forecast_note = (
        today_forecast.get('air_quality_note')
        or (
            forecast_summary.get('air_quality_note')
            if isinstance(forecast_summary, dict)
            else None
        )
        or ('未来逐日 AQI 暂缺。' if forecast_days else '')
    )

    # 旧画像评估没有可复核的天气点和预警版本。当天行动只使用本次核验的天气与预报。
    # 历史站内提醒与官方查询分开。站内记录缺失时不影响气象部门的消息。
    alerts = []
    if in_area and not elder_mode:
        try:
            if qweather_production_ready and weather and weather.is_extreme:
                _get_or_create_application_alert(weather_service, user_location, weather_data, alert_locations)
            alerts = _dashboard_visible_alerts(alert_locations, now=utcnow())
        except Exception:
            db.session.rollback()
            logger.warning("当天站内天气提醒记录暂不可用")

    # 用药提醒（根据天气触发；解除对 chronic_diseases / has_chronic_disease 非空的硬绑定）
    reminders = []
    # 大字页选中家人的天气不能触发照护人名下其他成员的用药提醒。
    if not elder_mode and not is_guest and qweather_production_ready and weather:
        now = utcnow()
        reminders_query = MedicationReminder.query.filter_by(
            user_id=current_user.id,
            is_active=True
        ).all()
        updated = False
        for reminder in reminders_query:
            if reminder.member_id:
                member = FamilyMember.query.filter_by(id=reminder.member_id, user_id=current_user.id).first()
                if not member:
                    continue
            triggered, reason = reminder_triggered(reminder, weather)
            if triggered:
                last_notified = reminder.last_notified_at
                if not last_notified or utc_to_local_date(last_notified) != utc_to_local_date(now):
                    reminder.last_notified_at = now
                    updated = True
                reminders.append({
                    'medicine_name': reminder.medicine_name,
                    'dosage': reminder.dosage,
                    'time_of_day': reminder.time_of_day,
                    'reason': reason
                })
        if updated:
            db.session.commit()

    notifications = []
    if not elder_mode and current_app.config.get('FEATURE_NOTIFICATIONS') and not is_guest:
        notifications = Notification.query.filter_by(user_id=current_user.id).order_by(
            Notification.created_at.desc()
        ).limit(5).all()

    if elder_mode:
        # 天气请求期间可能解绑或更改参考地点。重新核对后才读取联系人、建立行动授权。
        if elder_pair:
            elder_pair, current_ref, elder_label, elder_choices = elder_page()
            if current_ref != elder_ref:
                return redirect(url_for('user.elder_dashboard', care=elder_ref), code=303)
        emergency_contact = None
        if elder_pair and elder_pair.member_id:
            profiles = FamilyMemberProfile.query.join(FamilyMember).filter(
                FamilyMember.user_id == current_user.id,
                FamilyMember.id == elder_pair.member_id,
            ).all()
            for profile in profiles:
                contact = safe_json_loads(profile.contact_prefs, {})
                if isinstance(contact, dict) and contact.get('emergency_phone'):
                    emergency_contact = {
                        'name': contact.get('emergency_name') or '紧急联系人',
                        'phone': contact.get('emergency_phone')
                    }
                    break

        snapshot = {}
        elder_view = None
        if elder_pair:
            from services.action_events import record_seen
            record_seen(elder_pair, 'elder_mode', now=utcnow())
            snapshot = help_snapshot(elder_pair, utcnow().astimezone(LOCAL).date())

        # 画像查询或写入访问记录可能耗时。到期、跨日或时钟回拨时不再下发旧清单。
        prepared = utcnow()
        deadline = parse_stamp(weather_expiry)
        timely = deadline is not None and refreshed <= prepared < deadline
        if not timely:
            weather = weather_as_of = outdoor_window = sunrise = sunset = None
            weather_available = display_weather_available = heat_action_weather_ready = False
            air_quality_available = qweather_production_ready = False
            heat_result, heat_risk_label, heat_actions, weather_notices = None, '暂不可用', [], []
            role_action_cards, air_quality_forecast_note = {}, ''
            weather_expiry = _dashboard_expiry({}, {}, prepared)
        checkin_actions = list(heat_actions or [])
        if elder_pair:
            elder_view = bind_elder_page(
                elder_ref, checkin_actions, prepared, weather_expiry,
                legacy_report=timely and in_area and len(elder_choices) == 1 and not weather_available,
            )

        return render_template(
            'elder_dashboard.html',
            official_snapshot=official_snapshot,
            weather=weather if weather_available else None,
            weather_source_city=weather_source_city,
            weather_is_mock=weather_is_mock,
            weather_available=weather_available,
            display_weather_available=display_weather_available,
            heat_action_weather_ready=heat_action_weather_ready,
            air_quality_available=air_quality_available,
            qweather_production_ready=qweather_production_ready,
            weather_source_label=weather_source_name,
            demo_mode=demo_mode,
            weather_notices=weather_notices,
            weather_expiry=weather_expiry,
            weather_as_of=weather_as_of,
            elder_actions=checkin_actions[:3],
            emergency_contact=emergency_contact,
            heat_result=heat_result,
            heat_risk_label=heat_risk_label,
            heat_actions=heat_actions,
            checkin_actions=checkin_actions,
            outdoor_window=outdoor_window,
            role_action_cards=role_action_cards,
            sunrise=sunrise,
            sunset=sunset,
            air_quality_forecast_note=air_quality_forecast_note,
            elder_pair=elder_pair,
            elder_ref=elder_ref,
            elder_view=elder_view,
            elder_county_reference=in_area,
            elder_family_view=family_view,
            elder_label=elder_label,
            elder_choices=elder_choices,
            help_ref=snapshot.get('help_ref'),
            help_day=snapshot.get('day'),
            today_state=snapshot.get('state', {}),
            is_guest=is_guest
        )

    alert_now = utcnow()
    alert_cards = [card for alert in alerts if (card := _dashboard_alert_card(alert, now=alert_now))]

    return render_template('user_dashboard.html',
                         weather=weather if weather_available else None,
                         weather_source_city=weather_source_city,
                         weather_is_mock=weather_is_mock,
                         weather_available=weather_available,
                         display_weather_available=display_weather_available,
                         heat_action_weather_ready=heat_action_weather_ready,
                         air_quality_available=air_quality_available,
                         qweather_production_ready=qweather_production_ready,
                         weather_source_label=weather_source_name,
                         demo_mode=demo_mode,
                         weather_notices=weather_notices,
                         weather_expiry=weather_expiry,
                         weather_as_of=weather_as_of,
                         heat_result=heat_result,
                         heat_risk_label=heat_risk_label,
                         heat_actions=heat_actions,
                         outdoor_window=outdoor_window,
                         role_action_cards=role_action_cards,
                         sunrise=sunrise,
                         sunset=sunset,
                         forecast_summary=forecast_summary,
                         air_quality_forecast_note=air_quality_forecast_note,
                         dashboard_hero_theme=dashboard_hero_theme,
                         dashboard_metric_cards=dashboard_metric_cards,
                         family_members=family_members,
                         forecast_days=forecast_days,
                         alerts=alert_cards,
                         official_snapshot=official_snapshot,
                         reminders=reminders,
                         notifications=notifications,
                         is_guest=is_guest)


def elder_dashboard():
    """极简老人模式入口"""
    return user_dashboard(force_elder=True)


def _elder_mode_payload():
    payload = request.get_json(silent=True) if request.is_json else {}
    return payload if isinstance(payload, dict) else None


def handle_elder_mode_event(stage):
    from services.action_events import (
        InvalidTransition, _lock_pair, record_event, record_page_help, today_state as load_today_state,
    )
    from services.public_service import _notify_help_requested
    from services.user._helpers import _refresh_community_daily

    from core.action_codes import ACTION_CODES, selected_code
    from services.elder_actions import help_response, selected_pair, valid_elder_action

    payload = _elder_mode_payload()
    pair = selected_pair(payload) if payload is not None else None
    if pair is None:
        return jsonify({'ok': False, 'error': 'no_active_pair'}), 400
    action_id = selected_code(request.form, payload)
    actions_done = request.form.getlist('actions_done') if stage == 'self_reported' else []
    if not actions_done and stage == 'self_reported':
        raw = payload.get('actions_done', payload.get('action_id', []))
        actions_done = [raw] if isinstance(raw, str) else raw
    if (stage == 'action_selected' and (action_id is None or (
        'action_id' not in payload and 'action_id' not in request.form
    ))) or (
        stage == 'self_reported' and (
            not isinstance(actions_done, list) or len(actions_done) > len(ACTION_CODES)
            or any(type(item) is not str or item not in ACTION_CODES for item in actions_done)
            or ('actions_done' in payload and 'action_id' in payload)
        )
    ):
        return jsonify({'ok': False, 'error': 'invalid_action'}), 400
    try:
        if stage == 'help_requested':
            event = record_page_help(pair, 'elder_mode')
            try:
                if getattr(event, 'was_created', True):
                    _notify_help_requested(pair)
            except Exception:
                db.session.rollback()
                logger.warning('大字页求助已记录，通知流程异常')
        else:
            codes = [action_id] if stage == 'action_selected' else list(dict.fromkeys(actions_done))
            # 每条事件写入后会提交并释放锁。下次写入前重新核对归属、地点和整份清单。
            for key in codes or [None]:
                _lock_pair(pair, stage)
                checked = selected_pair(payload)
                now = utcnow()
                if (checked is None or checked.id != pair.id
                        or not valid_elder_action(checked, payload, stage, codes, now)):
                    db.session.rollback()
                    return jsonify({'ok': False, 'error': 'refresh_required'}), 400
                event = record_event(checked, stage, 'elder', 'elder_mode', action_id=key, now=now)
    except InvalidTransition as exc:
        db.session.rollback()
        return exc.to_response()
    try:
        _refresh_community_daily(pair.community_code, event.local_date)
    except Exception:
        if stage != 'help_requested':
            raise
        db.session.rollback()
        logger.warning('大字页求助已记录，汇总暂不可用')
    if stage == 'help_requested':
        return help_response(pair, event=event)
    return jsonify({
        'ok': True,
        'event_id': getattr(event, 'id', None),
        'state': load_today_state(pair, event.local_date),
        'actions_done_count': len(codes) if stage == 'self_reported' else 0,
    })


def handle_elder_mode_state():
    from services.elder_actions import help_response, selected_pair

    payload = _elder_mode_payload()
    pair = selected_pair(payload) if payload is not None else None
    if pair is None:
        return jsonify({'ok': False, 'error': 'no_active_pair'}), 400
    return help_response(pair)

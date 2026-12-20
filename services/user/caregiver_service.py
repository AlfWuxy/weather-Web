# -*- coding: utf-8 -*-
"""Caregiver-related routes and helpers."""
import logging
from datetime import datetime, timedelta
from math import ceil

from flask import current_app, flash, jsonify, make_response, redirect, render_template, request, session, url_for
from flask_login import current_user

from core.db_models import Community, DailyStatus, Debrief, FamilyMember, Pair, PairLink
from core.extensions import db
from core.guest import is_guest_user
from core.time_utils import ensure_utc_aware, today_local, utcnow
from core.weather import (
    get_consecutive_hot_days,
    get_weather_with_cache,
    is_heat_action_weather_ready,
    is_qweather_production_ready,
    weather_source_label,
)
from core.usage import log_usage_event
from core.heat_inputs import LOCAL, heat_notice, measurement, outdoor_notices
from services.action_events import help_status_index, pending_help, unverified_help_days
from services.family_revision import family_weather, weather_expiry, weather_window
from services.heat_action_service import HeatActionService
from services.warning_service import FAMILY_NO_REFERENCE, FAMILY_REFERENCES, REFERENCE_LABEL, family_weather_location
from utils.audit_log import log_security_event
from utils.database import atomic_transaction
from utils.parsers import json_or_none, safe_json_loads
from utils.validators import sanitize_input

from ._common import (
    AUTO_ESCALATE_STAGE,
    CARE_ROLES,
    CARE_ACTION_OPTIONS,
    HEAT_RISK_LABELS,
    RELAY_STAGE_LABELS,
    RELAY_STAGE_ORDER,
    _action_plan,
    _build_pair_action_link,
    _create_pair_link_record,
    _create_pair_record,
    _relay_stage_rank,
    _require_roles
)
from ._helpers import (
    _active_care_pairs,
    _auto_escalate_overdue_statuses,
    _build_caregiver_message,
    _build_community_snapshot,
    _build_recent_series,
    _open_help_statuses,
    _refresh_community_daily
)

logger = logging.getLogger(__name__)

_WEATHER_WAITING_LABEL = '天气更新中'


def _require_care_role():
    """照护域采用正向角色清单，避免 community 借路径写入照护数据。"""
    return _require_roles(*CARE_ROLES)


def _configured_location_suggestions():
    """返回配置中的都昌地点建议，不依赖 Community 数据表。"""
    configured = current_app.config.get('COMMUNITY_COORDS_GCJ') or {}
    return list(configured.keys()) if isinstance(configured, dict) else []


def _push_notice_state(pairs, channel_ready):
    """计算照护页推送提示四态。"""
    if not pairs:
        return 'none'
    if not channel_ready:
        return 'channel_unavailable'
    user_ready = bool(
        (getattr(current_user, 'wxpusher_uid', None) or '').strip()
        and getattr(current_user, 'push_enabled', False)
    )
    if not user_ready:
        return 'user_setup_required'
    return 'ready'


def _heat_weather_available(weather_data):
    """基础温湿热行动允许来源明确且新鲜的和风或 Open-Meteo 实况。"""
    return is_heat_action_weather_ready(weather_data)


def _build_weather_waiting_message(pair, action_link, *, expired=False):
    """天气不可用时只保留行动入口，不生成风险结论或风险建议。"""
    title = '【请重新核对天气】' if expired else '【天气更新中】'
    lines = [
        title if family_weather_location(pair) else '【请核对所在地天气】',
        '风险等级暂不显示。',
    ]
    lines.append(f'做到了或者需要帮忙，点这里告诉我：{action_link}  短码：{pair.short_code}')
    return '\n'.join(lines)


def _county_data(location):
    """仅允许已选的县参考点。实况失败时保留已核验的县级日预报提示。"""
    from core.constants import DEFAULT_CITY_LABEL

    if location != DEFAULT_CITY_LABEL:
        return {}
    try:
        raw, _ = get_weather_with_cache(location)
    except Exception:
        raw = None
        logger.warning("暂时无法读取县级天气")
    return family_weather(raw, utcnow())


def _usable_label(result):
    if (not isinstance(result, dict) or result.get('status') not in ('ok', 'degraded')
            or measurement(result.get('risk_score'), 0, 100) is None):
        return None
    return HEAT_RISK_LABELS.get(result.get('risk_level'))


def _load_heat_risk(location):
    """读取真实天气并计算热风险；任一步失败都返回不可用状态。"""
    if not location:
        return None, None, None
    started = utcnow()
    weather_data = _county_data(location)
    checked = utcnow()
    if checked < started or checked.astimezone(LOCAL).date() != started.astimezone(LOCAL).date():
        return {}, None, None
    end = weather_expiry(weather_data, checked)
    if not _heat_weather_available(weather_data):
        return weather_data, None, None
    try:
        consecutive_hot_days = get_consecutive_hot_days(
            location,
            today_max=weather_data.get('temperature_max'),
            weather_data=weather_data,
        )
        heat_result = HeatActionService().calculate_heat_risk(
            weather_data,
            consecutive_hot_days=consecutive_hot_days
        )
    except Exception:
        logger.warning("真实天气热风险计算失败，已停止输出结论", exc_info=True)
        return weather_data, None, None
    if not checked <= utcnow() < end:
        return {}, None, None
    risk_label = _usable_label(heat_result)
    return weather_data, heat_result, risk_label


def _create_pair_link(community_code):
    with atomic_transaction():
        link, token = _create_pair_link_record(
            caregiver_id=current_user.id,
            community_code=community_code,
            expires_after=timedelta(days=3),
            flush=True
        )
        log_security_event(
            action='short_code_generated',
            actor_id=getattr(current_user, 'id', None),
            actor_role=getattr(current_user, 'role', None),
            resource_type='pair_link',
            resource_id=str(link.id),
            extra_data={
                'short_code_hash': link.short_code_hash
            }
        )
    session['pair_link_token'] = token
    session['pair_link_id'] = link.id
    return link, token


def _create_pair(location_query, member_id=None):
    """Create a Pair directly (pilot default: child creates without elder redemption)."""
    location_query = sanitize_input(location_query, max_length=200) or ''
    location_query = location_query.strip()
    if not location_query:
        raise ValueError('location_query is required')

    with atomic_transaction():
        pair = _create_pair_record(
            caregiver_id=current_user.id,
            location_query=location_query,
            member_id=member_id,
            flush=True
        )
    # one-time banner
    session['created_pair_id'] = pair.id
    log_usage_event(
        'pair_created',
        user_id=current_user.id,
        pair_id=pair.id,
        member_id=member_id,
        source='web',
        meta={'weather_scope': 'county' if family_weather_location(pair) else 'unconfirmed'},
    )
    return pair


def _load_created_pair(pairs):
    created_id = request.args.get('created', type=int)
    if created_id and session.get('created_pair_id') == created_id:
        session.pop('created_pair_id', None)
        return next((p for p in pairs if p.id == created_id), None)
    return None


def _care_time(stamp):
    """数据库的无时区时间按 UTC 解读。跨日回应保留实际当地日期。"""
    return ensure_utc_aware(stamp).astimezone(LOCAL).strftime('%Y-%m-%d %H:%M') if stamp else None


def _weather_card_labels(result, heat_text, cold_text, wind_text):
    """综合分还会受到预报日最低温、连续高温及空气质量影响。没有单项提示不代表低分。"""
    active = set(result.get('active_hazards') or [])
    title = ('热风险' if active == {'heat'} else '低温风险' if active == {'cold'} else '今天的天气风险')
    kind = 'heat' if heat_text or 'heat' in active else 'cold' if cold_text or 'cold' in active else None
    parts = [text for text in (heat_text, cold_text, wind_text) if text]
    if 'heat' in active and not heat_text:
        if any(f.get('key') == 'night' for f in result.get('factor_scores', [])):
            parts.append('今日预报最低温偏高，请核对室温和休息条件。')
        else:
            parts.append('请核对往返时段的气温、体感和休息条件。')
    if 'air' in active:
        parts.append('请核对当地空气质量。')
    return title, kind, ' '.join(parts) or ('出发前再查当地预警和往返天气。' if result else '天气待更新')


def _build_pair_management_context(caregiver_mode=False):
    status_date = today_local()
    owned = _active_care_pairs().filter_by(caregiver_id=current_user.id).order_by(Pair.created_at.desc())
    pairs = owned.all()
    communities = Community.query.order_by(Community.name).all()
    family_members = []
    try:
        family_members = FamilyMember.query.filter_by(user_id=current_user.id).order_by(
            FamilyMember.created_at.desc()
        ).all()
    except Exception:
        db.session.rollback()
        logger.warning("加载家庭成员失败，已降级为空列表", exc_info=True)
    pair_ids = [pair.id for pair in pairs]
    if pair_ids:
        statuses = DailyStatus.query.filter(
            DailyStatus.pair_id.in_(pair_ids),
            DailyStatus.status_date == status_date
        ).all()
        overnight = _open_help_statuses(
            {pair.community_code for pair in pairs}, pair_ids, status_date - timedelta(days=1),
        )
        _auto_escalate_overdue_statuses(statuses + overnight, status_date, caregiver_id=current_user.id)
    # 每次只取一份已选的县级天气。即使有许多家庭，也不调用地址解析服务。
    county = next((code for pair in pairs if (code := family_weather_location(pair))), None)

    pair_cards = []
    # 浏览器无论位于哪个时区，都以都昌当天 20 点为准。
    deadline = datetime.combine(status_date, datetime.min.time(), tzinfo=LOCAL).replace(hour=20)
    member_map = {}
    member_ids = [p.member_id for p in pairs if getattr(p, 'member_id', None)]
    if member_ids:
        try:
            members = FamilyMember.query.filter(
                FamilyMember.user_id == current_user.id,
                FamilyMember.id.in_(member_ids)
            ).all()
            member_map = {m.id: m for m in members}
        except Exception:
            db.session.rollback()
            logger.warning("加载成员映射失败，已降级为空映射", exc_info=True)

    # 同一县点只算一次。不能因第一页第一位家人的授权状态影响其他家庭。
    county_weather = _county_data(county)
    checked = utcnow()
    end = weather_expiry(county_weather, checked)
    county_result, county_label = {}, None
    if _heat_weather_available(county_weather):
        try:
            consecutive_hot_days = get_consecutive_hot_days(
                county, today_max=county_weather.get('temperature_max'), weather_data=county_weather,
            )
            county_result = HeatActionService().calculate_heat_risk(
                county_weather, consecutive_hot_days=consecutive_hot_days,
            )
            county_label = _usable_label(county_result)
        except Exception:
            logger.warning("县点天气行动分暂不可用，保留独立天气提示")
    now = utcnow()
    if now < checked or now >= end or now.astimezone(LOCAL).date() != status_date:
        county_weather, county_label = {}, None
    source = weather_source_label(county_weather)
    notice = heat_notice(county_weather, at=now)
    outdoor = outdoor_notices(county_weather, at=now)
    window = weather_window(county_weather, now) if county_label or notice or outdoor else None

    def with_source(text):
        if not text:
            return None
        if source == 'Open-Meteo':
            text = text.replace('实况', '模型估算')
        return f'{source} · {text}'

    # 等待升级锁或天气期间可能已解绑、换家庭或改地点。签发行动链接前重新核对。
    if pair_ids:
        pairs = owned.filter(Pair.id.in_(pair_ids)).populate_existing().all()
    status_map = {row.pair_id: row for row in DailyStatus.query.filter(
        DailyStatus.pair_id.in_([p.id for p in pairs]), DailyStatus.status_date == status_date,
    ).populate_existing()} if pairs else {}
    created_pair = _load_created_pair(pairs)
    created_action_link = None
    for pair in pairs:
        status = status_map.get(pair.id)
        # 待办来自实际求助轮次，不能把曾经求助或跨日后刚刚自报当作当前处理结果。
        pending = pending_help(pair)
        awaiting = [item['date'] for item in pending if not item['help_acknowledged']]
        in_progress = [item['date'] for item in pending if item['help_acknowledged']]
        today_pending = any(item['date'] == status_date.isoformat() for item in pending)

        code = family_weather_location(pair)
        display_name = REFERENCE_LABEL if code else '未使用都昌县参考点'
        weather_data = county_weather if code else {}

        weather_available = bool(code and county_label)
        weather_share_available = weather_available and is_qweather_production_ready(weather_data)
        risk_label = county_label if weather_available else _WEATHER_WAITING_LABEL
        heat_result = county_result if weather_available else {}

        # 实况、日预报和风寒各自验时，不能由首个命中的温度阈值遮掉另一个信号。
        heat_text = with_source(notice) if code else None
        cold_text = with_source(outdoor.get('cold')) if code else None
        wind_text = with_source(outdoor.get('wind')) if code else None
        risk_title, alert_kind, alert_label = _weather_card_labels(heat_result, heat_text, cold_text, wind_text)

        confirmed = bool(status and status.confirmed_at)
        is_overdue = bool(now >= deadline and not confirmed)
        relay_stage = status.relay_stage if status and (today_pending or (
            not status.help_flag and not status.closed_at
        )) else None
        relay_stage_label = None
        if relay_stage and relay_stage != 'none':
            relay_stage_label = RELAY_STAGE_LABELS.get(relay_stage, relay_stage)
        member = member_map.get(pair.member_id) if getattr(pair, 'member_id', None) else None
        action_link = _build_pair_action_link(pair)
        if created_pair is pair:
            created_action_link = action_link
        reminder_message = (
            f'天气来自{REFERENCE_LABEL}，请另查家人所在地。\n' + _build_caregiver_message(
                pair,
                alert_kind=alert_kind,
                weather_data=weather_data,
                heat_result=heat_result,
                member=member,
                action_link=action_link
            )
            if weather_available and weather_share_available
            else _build_weather_waiting_message(pair, action_link)
        )
        pair_cards.append({
            'pair': pair,
            'status': status,
            'risk_title': risk_title,
            'risk_label': risk_label,
            'heat_result': heat_result,
            'weather_available': weather_available,
            'weather_share_available': weather_share_available,
            'weather_source_label': source if code and window else '',
            'weather_window': window if code else None,
            'heat_notice': heat_text,
            'cold_notice': cold_text,
            'wind_notice': wind_text,
            'alert_kind': alert_kind,
            'alert_label': alert_label,
            'location_display': display_name,
            'county_reference': bool(code),
            'temperature_max': weather_data.get('temperature_max') if weather_available else None,
            'temperature_min': weather_data.get('temperature_min') if weather_available else None,
            'elder_name': (member.name if member else None),
            'action_link': action_link,
            'reminder_message': (f"都昌时间 {window['day']}，这份天气有效到 {window['label']}。\n" + reminder_message
                                 if window and weather_share_available else reminder_message),
            'neutral_message': _build_weather_waiting_message(pair, action_link, expired=weather_share_available),
            'reported_at': _care_time(status.confirmed_at) if confirmed else None,
            'awaiting_ack': awaiting,
            'in_progress': in_progress,
            'unverified_days': unverified_help_days(pair),
            'is_overdue': is_overdue,
            'relay_stage': relay_stage,
            'relay_stage_label': relay_stage_label
        })

    if pair_cards or created_action_link:
        db.session.commit()

    push_channel_ready = bool((current_app.config.get('WXPUSHER_APP_TOKEN') or '').strip())
    context = {
        'created_pair': created_pair,
        'created_action_link': created_action_link,
        'pairs': pairs,
        'pair_cards': pair_cards,
        'status_map': status_map,
        'communities': communities,
        'family_members': family_members,
        'status_date': status_date,
        'deadline_ms': int(deadline.timestamp() * 1000),
        'pair_detail_endpoint': 'user.caregiver_pair_detail',
        'push_channel_ready': push_channel_ready,
        'push_notice_state': _push_notice_state(pairs, push_channel_ready),
        'location_suggestions': _configured_location_suggestions(),
        'family_references': (FAMILY_NO_REFERENCE, *FAMILY_REFERENCES),
    }

    if caregiver_mode:
        context.update({
            'pair_create_action': url_for('user.caregiver_pair_create'),
            'pair_escalate_action': url_for('user.caregiver_relay_escalate'),
            'pair_escalate_requires_id': True,
            'pair_backup_action': url_for('user.caregiver_relay_backup'),
            'pair_backup_requires_id': True,
        })

    # 生成行动链接和提交可能跨越天气期限。只撤下天气与复制话术，保留求助和确认入口。
    if window:
        served = utcnow()
        window['now'] = ceil(served.timestamp() * 1000)
        if served < now or window['now'] >= window['until']:
            for item in pair_cards:
                if item['weather_window']:
                    item.update(
                        weather_available=False, weather_share_available=False, weather_source_label='',
                        weather_window=None, heat_notice=None, cold_notice=None, wind_notice=None,
                        alert_label='天气待更新', alert_kind=None, temperature_max=None, temperature_min=None,
                        heat_result={}, risk_title=None, risk_label=_WEATHER_WAITING_LABEL,
                        reminder_message=item['neutral_message'],
                    )
    return context


def pair_management():
    """照护绑定管理"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法创建绑定，请注册/登录正式账号', 'error')
        return redirect(url_for('user.user_dashboard'))

    if request.method == 'POST':
        location_query = sanitize_input(request.form.get('location_query'), max_length=200)
        if not location_query:
            # backward-compatible name
            location_query = sanitize_input(request.form.get('community_code'), max_length=100)
        location_query = (location_query or '').strip()
        if not location_query:
            flash('请先选好天气按哪里看。', 'error')
            return redirect(url_for('user.pair_management'))

        member_id = request.form.get('member_id')
        try:
            member_id = int(member_id) if member_id and str(member_id).strip() else None
        except (TypeError, ValueError):
            member_id = None
        if member_id:
            member = FamilyMember.query.filter_by(id=member_id, user_id=current_user.id).first()
            if not member:
                member_id = None

        try:
            pair = _create_pair(location_query, member_id=member_id)
        except Exception:
            logger.warning("创建绑定失败")
            flash('创建失败，请检查输入后重试。', 'error')
            return redirect(url_for('user.pair_management'))
        return redirect(url_for('user.pair_management', created=pair.id))

    context = _build_pair_management_context()
    response = make_response(render_template('pair_management.html', **context))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def caregiver_dashboard():
    """旧照护入口，统一转向照护工作台。"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法进入照护工作台', 'error')
        return redirect(url_for('user.user_dashboard'))

    return redirect(url_for('user.pair_management'))


def caregiver_pair_create():
    """照护人创建绑定短码"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法创建绑定', 'error')
        return redirect(url_for('user.user_dashboard'))

    location_query = sanitize_input(request.form.get('location_query'), max_length=200)
    if not location_query:
        location_query = sanitize_input(request.form.get('community_code'), max_length=100)
    location_query = (location_query or '').strip()
    if not location_query:
        flash('请先选好天气按哪里看。', 'error')
        return redirect(url_for('user.pair_management'))

    member_id = request.form.get('member_id')
    try:
        member_id = int(member_id) if member_id and str(member_id).strip() else None
    except (TypeError, ValueError):
        member_id = None
    if member_id:
        member = FamilyMember.query.filter_by(id=member_id, user_id=current_user.id).first()
        if not member:
            member_id = None

    try:
        pair = _create_pair(location_query, member_id=member_id)
    except Exception:
        logger.warning("照护端创建绑定失败")
        flash('创建失败，请检查输入后重试。', 'error')
        return redirect(url_for('user.pair_management'))
    return redirect(url_for('user.pair_management', created=pair.id))


_CARE_CHECKS = ('已电话确认', '已当面确认', '待再次联系', '暂时未接通')
_MESSENGERS = ('子女', '孙辈', '配偶', '邻居', '村干部', '村医', '本人')
_MP_MESSENGERS = ('child', 'grandchild', 'spouse', 'neighbor', 'village_cadre',
                  'village_doctor', 'self')
_DELIVERY_CHANNELS = ('wechat_text', 'wechat_voice', 'phone_call', 'in_person')
_CARE_EVENTS = frozenset({'delivered', 'help_acknowledged', 'caregiver_verified', 'closed'})


def _active_care_pair(pair_id):
    """网页与小程序都排除已经解绑的关系和错连到其他家庭的档案。"""
    query = _active_care_pairs().filter(Pair.id == pair_id)
    if current_user.role != 'admin':
        query = query.filter(Pair.caregiver_id == current_user.id)
    return query.first_or_404()


def care_event_json():
    """同名日期或请求标记不能按 JSON 的最后一项静默覆盖。"""
    import json
    from werkzeug.datastructures import MultiDict

    if not request.is_json:
        return None
    try:
        fields = json.loads(request.get_data(), object_pairs_hook=MultiDict)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(fields, MultiDict) or any(len(fields.getlist(k)) != 1 for k in fields):
        return None
    return fields.to_dict()


def care_event_scope(payload, stage, *, mini=False):
    """两个入口共用日期和求助轮次。空引用明确表示打开页面时没有求助。"""
    from datetime import date
    from re import fullmatch

    fields = {'stage', 'script_version'} if mini else {'event', 'csrf_token'}
    fields.add('business_day')
    if stage == 'delivered':
        fields.update(('messenger_role', 'channel'))
    else:
        fields.add('help_ref')
    if set(payload) - fields or any(not isinstance(v, str) for v in payload.values()):
        raise ValueError('invalid_fields')
    if 'script_version' in payload and payload['script_version'] not in ('v1', 'v2'):
        raise ValueError('invalid_version')
    if ('messenger_role' in payload and payload['messenger_role'] not in
            (_MP_MESSENGERS if mini else _MESSENGERS)):
        raise ValueError('invalid_messenger')
    if 'channel' in payload and payload['channel'] not in _DELIVERY_CHANNELS:
        raise ValueError('invalid_channel')
    if ('channel' in payload) != ('messenger_role' in payload):
        raise ValueError('incomplete_delivery')
    scope = {}
    if 'business_day' in payload:
        day = date.fromisoformat(payload['business_day'])
        if payload['business_day'] != day.isoformat():
            raise ValueError('invalid_date')
        scope['expected_day'] = day
        if stage != 'delivered' and 'help_ref' not in payload:
            raise ValueError('missing_ref')
    if 'help_ref' in payload:
        ref = payload['help_ref']
        if not (fullmatch('[0-9a-f]{32}', ref) or
                (ref == '' and stage != 'help_acknowledged' and 'expected_day' in scope)):
            raise ValueError('invalid_ref')
        scope['help_ref'] = ref
    return scope


def refresh_care_counts(pair, business_day):
    """写入已提交，再刷新事件归属日和操作日。复核不会重新通知旧日家庭。"""
    refreshed = True
    for day in dict.fromkeys((business_day, today_local())):
        try:
            _refresh_community_daily(pair.community_code, day, notify=False)
        except Exception:
            db.session.rollback()
            logger.warning('照护动作已记录，社区汇总暂时无法刷新')
            refreshed = False
    return refreshed


def caregiver_pair_detail(pair_id):
    """照护关系详情"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法查看详情', 'error')
        return redirect(url_for('user.user_dashboard'))

    from core.action_codes import DEBRIEF_OPTIONS
    from services.action_events import today_state as load_today_state

    pair = _active_care_pair(pair_id)
    status_date = today_local()
    status_today = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
    recent_statuses = DailyStatus.query.filter(
        DailyStatus.pair_id == pair.id,
        DailyStatus.status_date.between(status_date - timedelta(days=6), status_date),
    ).order_by(DailyStatus.status_date.desc()).all()
    debrief_today = None
    if status_today and status_today.debrief_optin:
        entry = Debrief.query.filter_by(pair_id=pair.id, date=status_date).order_by(Debrief.id.desc()).first()
        if entry:
            debrief_today = {key: getattr(entry, key) for key, choices in DEBRIEF_OPTIONS.items()
                             if getattr(entry, key) in choices}
    community_snapshot = _build_community_snapshot(pair.community_code, status_date)
    action_link = _build_pair_action_link(pair)
    db.session.commit()
    wechat_template_url = url_for(
        'user.caregiver_wechat_template',
        short_code=pair.short_code,
        token=action_link.rsplit('/e/', 1)[-1].split('?', 1)[0] if '/e/' in action_link else None,
        reference='county' if family_weather_location(pair) else None,
    )
    actions_today = safe_json_loads(status_today.caregiver_actions, []) if status_today else []
    allowed = {item['id'] for item in CARE_ACTION_OPTIONS}
    if not isinstance(actions_today, list):
        actions_today = []
    actions_today = [v for v in actions_today if isinstance(v, str) and v in allowed]
    caregiver_note = status_today.caregiver_note if status_today and status_today.caregiver_note in _CARE_CHECKS else None
    action_state = load_today_state(pair, status_date)
    open_requests = pending_help(pair)
    risk_community = pair.community_code if family_weather_location(pair) else None
    recent_series = _build_recent_series(pair.id, days=7, end_date=status_date, risk_community=risk_community)
    # 事件时间以本轮为准，不显示旧版本日报遗留的上一轮确认时间。
    rounds = help_status_index(recent_statuses)
    received = {}
    for (_, day), history in rounds.items():
        reply = history.responses.get('help_acknowledged')
        if reply:
            received[day] = _care_time(reply.created_at)
    response = make_response(render_template(
        'caregiver_pair_detail.html',
        pair=pair,
        status_today=status_today,
        recent_statuses=recent_statuses,
        recent_series=recent_series,
        risk_community=risk_community,
        risk_labels=HEAT_RISK_LABELS.values(),
        care_time=_care_time,
        received=received,
        debrief_today=debrief_today,
        community_snapshot=community_snapshot,
        status_date=status_date,
        wechat_template_url=wechat_template_url,
        action_options=CARE_ACTION_OPTIONS,
        actions_today=actions_today,
        caregiver_note=caregiver_note,
        action_state=action_state,
        pending_help=open_requests,
        unverified_help_days=unverified_help_days(pair),
        care_checks=_CARE_CHECKS,
        messenger_roles=_MESSENGERS,
        messenger_channels=[
            {'id': 'wechat_text', 'label': '微信文字'},
            {'id': 'wechat_voice', 'label': '微信语音'},
            {'id': 'phone_call', 'label': '电话'},
            {'id': 'in_person', 'label': '当面'},
        ],
    ))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def caregiver_action_log(pair_id):
    """照护行动记录；扩展 event=delivered|help_acknowledged|caregiver_verified|closed。"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法记录行动', 'error')
        return redirect(url_for('user.user_dashboard'))

    pair = _active_care_pair(pair_id)
    wants_json = bool(request.is_json or 'application/json' in (request.headers.get('Accept') or ''))
    payload = care_event_json() if request.is_json else request.form.to_dict()

    def invalid_action():
        if wants_json:
            return jsonify({'ok': False, 'error': 'invalid_payload'}), 400
        flash('没有保存。请刷新并重新选择页面上的选项。', 'error')
        return redirect(url_for('user.caregiver_pair_detail', pair_id=pair.id))

    if not isinstance(payload, dict) or any(
        key != 'caregiver_actions' and len(request.form.getlist(key)) != 1 for key in request.form
    ):
        return invalid_action()
    if 'event' in payload:
        from services.action_events import InvalidTransition, record_event, today_state as load_today_state

        event_name = payload['event']
        if not isinstance(event_name, str) or event_name not in _CARE_EVENTS:
            return invalid_action()
        try:
            scope = care_event_scope(payload, event_name)
        except ValueError:
            return invalid_action()
        try:
            event = record_event(pair, event_name, 'caregiver', 'manual', **scope)
            if event_name == 'delivered' and getattr(event, 'was_created', True):
                log_usage_event(
                    'caregiver_delivered',
                    user_id=current_user.id,
                    pair_id=pair.id,
                    member_id=getattr(pair, 'member_id', None),
                    source='web',
                    meta={
                        'messenger_role': payload.get('messenger_role'),
                        'channel': payload.get('channel'),
                        'event': 'delivered',
                    },
                )
        except InvalidTransition as exc:
            db.session.rollback()
            if wants_json:
                return exc.to_response()
            flash('状态或日期已变化，这次没有写入。请按最新求助重新核对。', 'error')
            return redirect(url_for('user.caregiver_pair_detail', pair_id=pair.id))
        day = event.local_date
        refreshed = refresh_care_counts(pair, day)
        if wants_json:
            return jsonify({
                'ok': True,
                'event_id': event.id,
                'business_day': day.isoformat(),
                'summary_updated': refreshed,
                'state': load_today_state(pair, day),
            })
        if refreshed:
            flash(f'已记录 {day.isoformat()} 的照护动作。', 'success')
        else:
            flash(f'已记录 {day.isoformat()} 的照护动作。社区汇总待刷新。', 'warning')
        return redirect(url_for('user.caregiver_pair_detail', pair_id=pair.id))

    status_date = today_local()
    allowed_actions = {item['id'] for item in CARE_ACTION_OPTIONS}
    actions = list(dict.fromkeys(request.form.getlist('caregiver_actions')))
    note = request.form.get('caregiver_note', '')
    if (request.is_json or set(payload) - {'csrf_token', 'caregiver_actions', 'caregiver_note', 'business_day'}
            or request.form.get('business_day', status_date.isoformat()) != status_date.isoformat()
            or not set(actions).issubset(allowed_actions)
            or note not in ('', *_CARE_CHECKS)
            or not (set(payload) & {'caregiver_actions', 'caregiver_note'})):
        return invalid_action()
    status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
    weather_waiting = False
    if not status:
        location = family_weather_location(pair)
        _weather_data, _heat_result, risk_label = _load_heat_risk(location)
        if today_local() != status_date:
            return invalid_action()
        weather_waiting = risk_label is None
        status = DailyStatus(
            pair_id=pair.id,
            status_date=status_date,
            community_code=pair.community_code,
            risk_level=risk_label
        )
        db.session.add(status)

    status.caregiver_actions = json_or_none(actions)
    status.caregiver_note = note or None
    db.session.commit()
    log_usage_event(
        'feedback_submitted',
        user_id=current_user.id,
        pair_id=pair.id,
        member_id=getattr(pair, 'member_id', None),
        source='web',
        meta={'caregiver_actions_count': len(actions), 'has_note': bool(note)},
    )
    if weather_waiting:
        flash('行动记录已保存。天气更新后会补充今日风险。', 'warning')
    else:
        flash('行动记录已保存。', 'success')
    return redirect(url_for('user.caregiver_pair_detail', pair_id=pair.id))


def caregiver_wechat_template():
    """照护人微信模板"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))

    short_code = sanitize_input(request.args.get('short_code'), max_length=12)
    token = sanitize_input(request.args.get('token'), max_length=200)
    # 兼容旧链接携带地点的情况。仅由当前有权查看的照护关系确定范围，不采用网址写入的地点。
    requested_county = request.args.getlist('reference') == ['county'] or 'community_code' in request.args
    pair = None
    action_link = None

    if short_code:
        pair_query = Pair.query.filter_by(short_code=short_code, status='active')
        if getattr(current_user, 'role', None) != 'admin':
            pair_query = pair_query.filter_by(caregiver_id=current_user.id)
        pair = pair_query.first()
        if pair and not token:
            action_link = _build_pair_action_link(pair)
            db.session.commit()
            token = action_link.rsplit('/e/', 1)[-1].split('?', 1)[0] if '/e/' in action_link else None

    if action_link is None:
        if token:
            action_link = url_for(
                'public.elder_token_entry',
                token=token,
                short_code=short_code,
                _external=False,
            )
        else:
            action_link = url_for(
                'public.elder_entry',
                short_code=short_code,
                _external=False,
            )

    risk_label = None
    actions = []
    weather_data = None
    weather_available = False
    location = family_weather_location(pair) if requested_county else None
    if location:
        weather_data, _heat_result, risk_label = _load_heat_risk(location)
        weather_available = (
            risk_label is not None
            and is_qweather_production_ready(weather_data)
        )
        if weather_available:
            actions = _action_plan(risk_label, weather_data=weather_data, heat_result=_heat_result)

    window = weather_window(weather_data, utcnow()) if weather_available else None
    weather_available = bool(window and window['now'] < window['until'])
    neutral_title = '【请重新核对天气】' if weather_available else '【天气更新中】'
    neutral = '\n'.join((
        neutral_title if location else '【请核对所在地天气】',
        '风险等级暂不显示。',
        f'做到了或者需要帮忙，点这里告诉我：{action_link}',
        f'短码：{short_code or "请填写"}',
    ))
    if weather_available:
        message_lines = [
            '【天气行动提醒】',
            f"都昌时间 {window['day']}，这份天气有效到 {window['label']}。",
            f'做到了或者需要帮忙，点这里告诉我：{action_link}',
            f'短码：{short_code or "请填写"}'
        ]
        message_lines.insert(1, f'天气来自{REFERENCE_LABEL}，请另查家人所在地。')
        message_lines.append(f'今天的风险等级：{risk_label}')
        message_lines.append('今天可以做的事（不是医疗诊断或治疗建议）：')
        for item in actions:
            message_lines.append(f'- {item["title"]}：{item["detail"]}')
        message_lines.append('如需帮助请点“做不到，需要帮助”并直接联系家人。')
    else:
        message_lines = [neutral]

    return render_template(
        'caregiver_wechat_template.html',
        message='\n'.join(message_lines),
        weather_window=window if weather_available else None,
        neutral_message=neutral,
        action_link=action_link,
        short_code=short_code,
        community_code=location,
        county_reference=bool(location),
        weather=weather_data,
        weather_available=weather_available,
    )


def _handle_pair_escalate(pair_id, redirect_url, target_stage=None):
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式不能转给下一位', 'error')
        return redirect(url_for('user.user_dashboard'))

    query = Pair.query.filter_by(id=pair_id)
    if getattr(current_user, 'role', None) != 'admin':
        query = query.filter_by(caregiver_id=current_user.id)
    pair = query.first_or_404()

    status_date = today_local()
    status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()

    if not status:
        location = family_weather_location(pair)
        _weather_data, _heat_result, risk_label = _load_heat_risk(location)
        status = DailyStatus(
            pair_id=pair.id,
            status_date=status_date,
            community_code=pair.community_code,
            risk_level=risk_label
        )
        db.session.add(status)

    stages = RELAY_STAGE_ORDER
    current_stage = status.relay_stage or 'none'
    if target_stage:
        if target_stage not in stages:
            flash('没能转给下一位，请刷新页面再试。', 'error')
            return redirect(redirect_url)
        if _relay_stage_rank(current_stage) >= _relay_stage_rank(target_stage):
            flash('已经转到更后面的人了', 'info')
        else:
            status.relay_stage = target_stage
            stage_label = RELAY_STAGE_LABELS.get(target_stage, target_stage)
            flash(f'已标记为{stage_label}', 'success')
    else:
        try:
            next_index = stages.index(current_stage) + 1
        except ValueError:
            next_index = 1
        if next_index >= len(stages):
            flash('已经转到最后一位了', 'info')
        else:
            next_stage = stages[next_index]
            status.relay_stage = next_stage
            stage_label = RELAY_STAGE_LABELS.get(next_stage, next_stage)
            flash(f'已记下：转给{stage_label}', 'success')
    db.session.commit()
    _refresh_community_daily(pair.community_code, status_date)
    return redirect(redirect_url)


def pair_escalate(pair_id):
    """升级链推进"""
    return _handle_pair_escalate(pair_id, url_for('user.pair_management'))


def pair_backup_contact(pair_id):
    """标记已联系备选联系人"""
    return _handle_pair_escalate(pair_id, url_for('user.pair_management'), target_stage=AUTO_ESCALATE_STAGE)


def caregiver_relay_escalate():
    """照护人升级链推进"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))

    pair_id = request.form.get('pair_id', type=int)
    if not pair_id:
        flash('缺少照护关系', 'error')
        return redirect(url_for('user.pair_management'))
    return _handle_pair_escalate(pair_id, url_for('user.caregiver_pair_detail', pair_id=pair_id))


def caregiver_relay_backup():
    """照护人标记备选联系人已联系"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))

    pair_id = request.form.get('pair_id', type=int)
    if not pair_id:
        flash('缺少照护关系', 'error')
        return redirect(url_for('user.pair_management'))
    return _handle_pair_escalate(
        pair_id,
        url_for('user.caregiver_pair_detail', pair_id=pair_id),
        target_stage=AUTO_ESCALATE_STAGE
    )

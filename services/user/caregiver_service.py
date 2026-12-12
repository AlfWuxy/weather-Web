# -*- coding: utf-8 -*-
"""Caregiver-related routes and helpers."""
import logging
from datetime import datetime, timedelta

from flask import current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user

from core.db_models import Community, DailyStatus, Debrief, FamilyMember, Pair, PairLink
from core.extensions import db
from core.guest import is_guest_user
from core.time_utils import ensure_utc_aware, now_local, today_local, utcnow, local_datetime_to_utc
from core.constants import DEFAULT_CITY_LABEL
from core.heat_inputs import LOCAL, checked_weather, heat_ready, heat_notice, outdoor_notices
from core.weather import (
    verified_heat_window,
    get_weather_with_cache,
)
from core.usage import log_usage_event
from core.resource_budget import ResourceLimitError, setting
from services.heat_action_service import HeatActionService
from utils.audit_log import log_security_event
from utils.database import atomic_transaction
from utils.parsers import json_or_none, safe_json_loads
from utils.validators import sanitize_input

from ._common import (
    AUTO_ESCALATE_STAGE,
    CARE_ACTION_OPTIONS,
    HEAT_RISK_LABELS,
    RELAY_STAGE_LABELS,
    RELAY_STAGE_ORDER,
    _build_pair_action_link,
    _create_pair_link_record,
    _create_pair_record,
    _relay_stage_rank,
    _require_roles
)
from ._helpers import (
    _auto_escalate_overdue_statuses,
    _build_caregiver_message,
    _build_community_snapshot,
    _build_recent_series,
    _refresh_community_daily
)

logger = logging.getLogger(__name__)

_WEATHER_WAITING_LABEL = '天气更新中'


def _heat_weather_available(weather_data):
    return heat_ready(weather_data)


def _build_weather_waiting_message(signals):
    """公开话术与私人行动链接分开复制。"""
    lines = ['【天气更新中】', '风险等级暂不显示。先核对当地官方预警和去程、回程天气。']
    if signals:
        lines.extend([f'都昌县参考点 · QWeather · {now_local():%m月%d日 %H:%M} 整理（北京时间）', *signals])
    lines.append('家人可单独发来行动链接。需要帮助时请直接联系家人或社区。')
    return '\n'.join(lines)


def _county_weather(status_date, *, enabled=True):
    """单独保留可核验的气温和风速。所有入口都不读取或转发私人地址。"""
    raw = None
    if enabled:
        try:
            raw, _ = get_weather_with_cache(DEFAULT_CITY_LABEL)
        except Exception as exc:
            logger.warning("加载县级天气失败，异常类型=%s", type(exc).__name__)
    heat_signal, notices = heat_notice(raw), outdoor_notices(raw)
    weather = checked_weather(raw, day=status_date)
    result, level = {}, None
    if weather is not None:
        try:
            window = verified_heat_window(DEFAULT_CITY_LABEL, weather, status_date)
            result = HeatActionService().calculate_heat_risk(weather, consecutive_hot_days=window)
            level = HEAT_RISK_LABELS.get(result.get('risk_level'))
        except Exception as exc:
            logger.warning("暂不分档，异常类型=%s", type(exc).__name__)
            result = {}
    return weather, result, level, heat_signal, notices


def _family_text(weather, level, heat_signal, notices):
    if level:
        return _build_caregiver_message(weather, level)
    return _build_weather_waiting_message(([heat_signal] if heat_signal else []) + list(notices.values()))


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
                'community_code': community_code,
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
    )
    return pair


def _load_created_pair():
    created_pair = None
    created_id = request.args.get('created', type=int)
    if created_id and session.get('created_pair_id') == created_id:
        created_pair = Pair.query.filter_by(id=created_id, caregiver_id=current_user.id).first()
        session.pop('created_pair_id', None)
    return created_pair


def _local_stamp(value, *, on_day=None):
    """数据库按 UTC 存储，照护端只显示核对过的北京时间。"""
    try:
        stamp = ensure_utc_aware(value)
        if not stamp or stamp > utcnow():
            return None
        local = stamp.astimezone(LOCAL)
        if on_day is not None:
            return local.strftime('%H:%M') if local.date() == on_day else None
        return local.strftime('%Y-%m-%d %H:%M')
    except (AttributeError, OverflowError, ValueError, TypeError):
        return None


def _build_pair_management_context(caregiver_mode=False):
    created_pair = _load_created_pair()
    status_date = today_local()
    page_size = min(50, max(1, setting("PAIR_LIST_PAGE_SIZE", 20)))
    page = max(1, min(request.args.get("page", 1, type=int), 10000))
    pairs = Pair.query.filter_by(caregiver_id=current_user.id, status='active').order_by(
        Pair.created_at.desc(), Pair.id.desc()).offset((page - 1) * page_size).limit(page_size + 1).all()
    has_more = len(pairs) > page_size
    pairs = pairs[:page_size]
    # 同一页只取一次，且在生成私人链接之前完成天气读取。
    weather_data, heat_result, level, heat_signal, notices = _county_weather(status_date, enabled=bool(pairs))
    reminder_message = _family_text(weather_data, level, heat_signal, notices)
    weather_available = level is not None
    risk_label = level or _WEATHER_WAITING_LABEL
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
    status_map = {}
    if pair_ids:
        statuses = DailyStatus.query.filter(
            DailyStatus.pair_id.in_(pair_ids),
            DailyStatus.status_date == status_date
        ).all()
        _auto_escalate_overdue_statuses(statuses, status_date)
        status_map = {status.pair_id: status for status in statuses}
    created_action_link = None
    if created_pair:
        created_action_link = _build_pair_action_link(created_pair)

    pair_cards = []
    now = utcnow()
    # 计算本地时间晚上8点的 UTC 时间
    local_deadline = datetime.combine(status_date, datetime.min.time()).replace(hour=20)
    deadline = local_datetime_to_utc(local_deadline)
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

    for pair in pairs:
        status = status_map.get(pair.id)
        alert_kind = None
        alert_label = '天气待更新'
        if weather_available:
            if heat_signal or level in ('高风险', '极高'):
                alert_kind = 'heat'
                alert_label = '高温参考' if heat_signal else '湿热参考'
            elif 'cold' in notices:
                alert_kind = 'cold'
                alert_label = '低温参考'
            elif 'wind' in notices:
                alert_label = '风速参考'
            else:
                alert_label = '请核对当地预警'

        confirmation = _local_stamp(status.confirmed_at, on_day=status_date) if status else None
        is_overdue = bool(now >= deadline and not confirmation)
        relay_stage = status.relay_stage if status else None
        relay_stage_label = None
        if relay_stage and relay_stage != 'none':
            relay_stage_label = RELAY_STAGE_LABELS.get(relay_stage, relay_stage)
        member = member_map.get(pair.member_id) if getattr(pair, 'member_id', None) else None
        action_link = _build_pair_action_link(pair)
        pair_cards.append({
            'pair': pair,
            'status': status,
            'risk_label': risk_label,
            'heat_result': heat_result,
            'heat_signal': heat_signal,
            'notices': notices,
            'weather_available': weather_available,
            'alert_kind': alert_kind,
            'alert_label': alert_label,
            'location_display': '都昌县参考点',
            'temperature_max': weather_data.get('temperature_max') if weather_available else None,
            'temperature_min': weather_data.get('temperature_min') if weather_available else None,
            'elder_name': (member.name if member else None),
            'action_link': action_link,
            'reminder_message': reminder_message,
            'help_flag': bool(status and status.help_flag),
            'confirmed_local': confirmation,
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
        'confirmation_deadline': deadline.isoformat(timespec='seconds'),
        'push_channel_ready': push_channel_ready,
        'pair_page': page,
        'pair_has_more': has_more,
    }

    if caregiver_mode:
        context.update({
            'pair_create_action': url_for('user.caregiver_pair_create'),
            'pair_escalate_action': url_for('user.caregiver_relay_escalate'),
            'pair_escalate_requires_id': True,
            'pair_backup_action': url_for('user.caregiver_relay_backup'),
            'pair_backup_requires_id': True,
            'pair_detail_endpoint': 'user.caregiver_pair_detail'
        })

    return context


def pair_management():
    """照护绑定管理"""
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
            flash('请填写老人所在地（支持任意中文地点）', 'error')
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
        except ResourceLimitError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('user.pair_management'))
        except Exception as exc:
            logger.warning("创建绑定失败，异常类型=%s", type(exc).__name__)
            flash('创建失败，请检查输入后重试。', 'error')
            return redirect(url_for('user.pair_management'))
        return redirect(url_for('user.pair_management', created=pair.id))

    context = _build_pair_management_context()
    return render_template('pair_management.html', **context)


def caregiver_dashboard():
    """照护人工作台"""
    if not _require_roles('caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法进入照护工作台', 'error')
        return redirect(url_for('user.user_dashboard'))

    context = _build_pair_management_context(caregiver_mode=True)
    return render_template('pair_management.html', **context)


def caregiver_pair_create():
    """照护人创建绑定短码"""
    if is_guest_user(current_user):
        flash('游客模式无法创建绑定', 'error')
        return redirect(url_for('user.caregiver_dashboard'))

    location_query = sanitize_input(request.form.get('location_query'), max_length=200)
    if not location_query:
        location_query = sanitize_input(request.form.get('community_code'), max_length=100)
    location_query = (location_query or '').strip()
    if not location_query:
        flash('请填写老人所在地（支持任意中文地点）', 'error')
        return redirect(url_for('user.caregiver_dashboard'))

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
    except ResourceLimitError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('user.caregiver_dashboard'))
    except Exception as exc:
        logger.warning("照护端创建绑定失败，异常类型=%s", type(exc).__name__)
        flash('创建失败，请检查输入后重试。', 'error')
        return redirect(url_for('user.caregiver_dashboard'))
    return redirect(url_for('user.caregiver_dashboard', created=pair.id))


def caregiver_pair_detail(pair_id):
    """照护关系详情"""
    if not _require_roles('caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法查看详情', 'error')
        return redirect(url_for('user.user_dashboard'))

    query = Pair.query.filter_by(id=pair_id)
    if getattr(current_user, 'role', None) != 'admin':
        query = query.filter_by(caregiver_id=current_user.id)
    pair = query.first_or_404()

    status_date = today_local()
    status_today = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
    recent_statuses = DailyStatus.query.filter_by(pair_id=pair.id).order_by(
        DailyStatus.status_date.desc()
    ).limit(7).all()
    recent_series = _build_recent_series(pair.id, days=7)
    debrief_today = Debrief.query.filter_by(pair_id=pair.id, date=status_date).first()
    community_snapshot = _build_community_snapshot(pair.community_code, status_date)
    wechat_template_url = url_for('user.caregiver_wechat_template')
    actions_today = safe_json_loads(status_today.caregiver_actions, []) if status_today else []
    if not isinstance(actions_today, list):
        actions_today = []
    caregiver_note = status_today.caregiver_note if status_today else None

    return render_template(
        'caregiver_pair_detail.html',
        pair=pair,
        status_today=status_today,
        recent_statuses=recent_statuses,
        recent_series=recent_series,
        debrief_today=debrief_today,
        community_snapshot=community_snapshot,
        status_date=status_date,
        pair_created=_local_stamp(pair.created_at),
        pair_active=_local_stamp(pair.last_active_at),
        confirmed_local=_local_stamp(status_today.confirmed_at, on_day=status_date) if status_today else None,
        wechat_template_url=wechat_template_url,
        action_options=CARE_ACTION_OPTIONS,
        actions_today=actions_today,
        caregiver_note=caregiver_note
    )


def caregiver_action_log(pair_id):
    """照护行动记录"""
    if not _require_roles('caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法记录行动', 'error')
        return redirect(url_for('user.user_dashboard'))

    query = Pair.query.filter_by(id=pair_id)
    if getattr(current_user, 'role', None) != 'admin':
        query = query.filter_by(caregiver_id=current_user.id)
    pair = query.first_or_404()

    status_date = today_local()
    status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
    weather_waiting = False
    if not status:
        _, _, risk_label, _, _ = _county_weather(status_date)
        weather_waiting = risk_label is None
        status = DailyStatus(
            pair_id=pair.id,
            status_date=status_date,
            community_code=pair.community_code,
            risk_level=risk_label
        )
        db.session.add(status)

    allowed_actions = {item['id'] for item in CARE_ACTION_OPTIONS}
    actions = [item for item in request.form.getlist('caregiver_actions') if item in allowed_actions]
    note = sanitize_input(request.form.get('caregiver_note'), max_length=300)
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
        flash('行动记录已保存。本次天气未核实，请另行核对当地预警。', 'warning')
    else:
        flash('行动记录已保存。', 'success')
    return redirect(url_for('user.caregiver_pair_detail', pair_id=pair.id))


def caregiver_wechat_template():
    """照护人微信模板"""
    if not _require_roles('caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    # 旧书签可能带短码和私人令牌。先清除查询参数，不在天气模板加载任何配对。
    if request.query_string:
        response = redirect(url_for('user.caregiver_wechat_template'))
        response.headers['Referrer-Policy'] = 'no-referrer'
    else:
        weather, _, level, heat_signal, notices = _county_weather(today_local())
        response = current_app.make_response(render_template(
            'caregiver_wechat_template.html',
            message=_family_text(weather, level, heat_signal, notices),
            weather_available=level is not None,
        ))
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


def _handle_pair_escalate(pair_id, redirect_url, target_stage=None):
    if is_guest_user(current_user):
        flash('游客模式无法升级', 'error')
        return redirect(url_for('user.user_dashboard'))

    query = Pair.query.filter_by(id=pair_id)
    if getattr(current_user, 'role', None) != 'admin':
        query = query.filter_by(caregiver_id=current_user.id)
    pair = query.first_or_404()

    status_date = today_local()
    status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()

    if not status:
        _, _, risk_label, _, _ = _county_weather(status_date)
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
            flash('升级阶段无效', 'error')
            return redirect(redirect_url)
        if _relay_stage_rank(current_stage) >= _relay_stage_rank(target_stage):
            flash('已在更高阶段', 'info')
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
            flash('已是最高级别', 'info')
        else:
            next_stage = stages[next_index]
            status.relay_stage = next_stage
            stage_label = RELAY_STAGE_LABELS.get(next_stage, next_stage)
            flash(f'升级已记录（{stage_label}）', 'success')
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
    if not _require_roles('caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    pair_id = request.form.get('pair_id', type=int)
    if not pair_id:
        flash('缺少照护关系', 'error')
        return redirect(url_for('user.caregiver_dashboard'))
    return _handle_pair_escalate(pair_id, url_for('user.caregiver_pair_detail', pair_id=pair_id))


def caregiver_relay_backup():
    """照护人标记备选联系人已联系"""
    if not _require_roles('caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    pair_id = request.form.get('pair_id', type=int)
    if not pair_id:
        flash('缺少照护关系', 'error')
        return redirect(url_for('user.caregiver_dashboard'))
    return _handle_pair_escalate(
        pair_id,
        url_for('user.caregiver_pair_detail', pair_id=pair_id),
        target_stage=AUTO_ESCALATE_STAGE
    )

# -*- coding: utf-8 -*-
"""Caregiver-related routes and helpers."""
import logging
from datetime import datetime, timedelta

from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user

from core.action_codes import HELP_NOTE_OPTIONS, visible_debrief
from core.db_models import Community, DailyStatus, Debrief, FamilyMember, Pair
from core.extensions import db
from core.guest import is_guest_user
from core.time_utils import today_local, utcnow, local_datetime_to_utc, utc_to_local_datetime
from core.weather import normalize_location_name
from core.usage import log_usage_event, pair_event_references
from core.resource_budget import ResourceLimitError, setting
from services.care_activity import (
    AUTO_ESCALATE_STAGE,
    RELAY_STAGE_LABELS,
    RELAY_STAGE_ORDER,
    auto_escalate_overdue_statuses,
    community_snapshot,
    find_daily_status,
    get_or_create_daily_status,
    recent_pair_series,
    refresh_community_daily,
    relay_stage_rank,
)
from services.care_guidance import WEATHER_WAITING_LABEL, action_plan, load_heat_risk
from services.family_reminders import sharing_window
from services.pairing import (
    build_pair_action_link, build_pair_action_links, create_pair_link_record, create_pair_record,
    members_for_caregiver_pairs,
)
from services.location_resolver import resolve_location
from services.weather_alerts import care_temperature_trigger
from utils.audit_log import log_security_event
from utils.database import atomic_transaction
from utils.parsers import json_or_none, safe_json_loads
from utils.validators import sanitize_input

from ._common import (
    CARE_ACTION_OPTIONS,
    _require_roles
)
from ._helpers import (
    _build_caregiver_message,
    _reminder_entry,
)

logger = logging.getLogger(__name__)


def _build_weather_waiting_message(pair, action_link, *, member=None, entry=None):
    """天气缺失或到期时只转发联系说明。"""
    return _build_caregiver_message(pair, action_link=action_link, member=member, entry=entry)


def _reminder_content(pair, action_link, window, *, weather=None, member=None,
                      alert_kind=None, risk_label=None, actions=()):
    entry = _reminder_entry(pair, action_link)
    neutral = _build_weather_waiting_message(pair, action_link, member=member, entry=entry)
    message = neutral
    if window and neutral:
        message = _build_caregiver_message(
            pair, alert_kind, weather, member, action_link, entry=entry,
            window=window, risk_label=risk_label, actions=actions,
        )
    return {'reminder_message': message, 'neutral_message': neutral, 'reminder_entry': entry,
            'weather_window': window if message else None}


def _create_pair_link(community_code):
    with atomic_transaction():
        link, token = create_pair_link_record(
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
        pair = create_pair_record(
            caregiver_id=current_user.id,
            location_query=location_query,
            member_id=member_id,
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


def _location_card_weather(code):
    """同地点共用的卡片展示字段，天气未获准或评估失败时不输出风险结论。"""
    waiting = {
        'weather_available': False, 'risk_label': WEATHER_WAITING_LABEL, 'heat_result': {},
        'alert_kind': None, 'alert_label': '天气待更新', 'temperature_max': None, 'temperature_min': None,
    }
    if not code:
        return waiting
    weather, heat_result, risk_label = load_heat_risk(code, tolerate_cache_failure=True)
    if risk_label is None:
        return waiting

    maximum, minimum = weather.get('temperature_max'), weather.get('temperature_min')
    alert_kind = care_temperature_trigger(maximum, minimum)
    alert_label = '未触发站内高低温提醒'
    if alert_kind == 'heat':
        alert_label = f'站内高温提醒（{float(maximum):.0f}°C）'
    elif alert_kind == 'cold':
        alert_label = f'站内低温提醒（{float(minimum):.0f}°C）'
    return {
        'weather_available': True, 'risk_label': risk_label, 'heat_result': heat_result,
        'share_window': sharing_window(weather),
        'alert_kind': alert_kind, 'alert_label': alert_label, 'temperature_max': maximum, 'temperature_min': minimum,
    }


def _care_time(value, *, same_day=None):
    """显示实际本地时间。与记录日期不同时也显示日期，避免跨日误读。"""
    local = utc_to_local_datetime(value)
    if local is None:
        return '暂无记录'
    clock = local.strftime('%H:%M')
    if same_day == local.date():
        return clock
    year = f'{local.year}年' if same_day is None or local.year != same_day.year else ''
    return f'{year}{local.month}月{local.day}日 {clock}'


def _care_timezone():
    timezone = current_app.config.get('APP_TIMEZONE') or 'Asia/Shanghai'
    return '北京时间' if timezone == 'Asia/Shanghai' else timezone


def _care_form_actions(pair):
    """只接受固定动作。旧页面或其他入口的备注不能进入照护记录。"""
    allowed = {item['id'] for item in CARE_ACTION_OPTIONS}
    actions = request.form.getlist('caregiver_actions')
    if (request.files or set(request.form) - {'csrf_token', 'caregiver_actions', 'caregiver_note', 'short_code'}
            or request.form.getlist('short_code') not in ([], [pair.short_code])
            or any(request.form.getlist('caregiver_note'))
            or len(actions) != len(set(actions)) or not set(actions) <= allowed):
        return None
    return actions


# 按钮只记录下一步，不能暗示系统已经代为联系。
_RELAY_BUTTONS = {
    'none': '记下要联系家属',
    'caregiver': '记下要联系备选联系人',
    'backup': '记下要联系社区',
    'community': '记下需要紧急帮助',
}


def _handoff_message(stage):
    if stage == 'emergency':
        return '已记下需要紧急帮助。请直接打电话求助，网页不会代拨。'
    return f'已记下下一步要联系{RELAY_STAGE_LABELS[stage]}。请直接联系对方，确认谁能帮忙。'


def _build_pair_management_context(*, created_pair, caregiver_mode):
    status_date = today_local()
    page_size = min(50, max(1, setting("PAIR_LIST_PAGE_SIZE", 20)))
    page = max(1, min(request.args.get("page", 1, type=int), 10000))
    pairs = Pair.query.filter_by(caregiver_id=current_user.id).order_by(
        Pair.created_at.desc(), Pair.id.desc()).offset((page - 1) * page_size).limit(page_size + 1).all()
    has_more = len(pairs) > page_size
    pairs = pairs[:page_size]
    # 地点解析使用独立短事务，必须发生在行动 token 等页面写操作之前。
    resolved_by_label = {}
    for pair in pairs:
        label = (pair.location_query or pair.community_code or '').strip()
        if label not in resolved_by_label:
            resolved_by_label[label] = resolve_location(label)
    communities = Community.query.order_by(Community.name).all()
    # 成员读取失败会回滚会话，须先完成这两处读取，再升级状态或生成行动链接。
    family_members = []
    try:
        family_members = FamilyMember.query.with_entities(
            FamilyMember.id, FamilyMember.name, FamilyMember.relation,
        ).filter_by(user_id=current_user.id).order_by(FamilyMember.created_at.desc()).all()
    except Exception as exc:
        db.session.rollback()
        logger.warning("加载家庭成员失败，已降级为空列表，异常类型=%s", type(exc).__name__)
    try:
        member_map = members_for_caregiver_pairs(current_user.id, pairs)
    except Exception as exc:
        db.session.rollback()
        logger.warning("加载成员映射失败，已降级为空映射，异常类型=%s", type(exc).__name__)
        member_map = {}

    pair_ids = [pair.id for pair in pairs]
    status_map = {}
    if pair_ids:
        statuses = DailyStatus.query.filter(
            DailyStatus.pair_id.in_(pair_ids),
            DailyStatus.status_date == status_date
        ).all()
        auto_escalate_overdue_statuses(statuses, status_date)
        status_map = {status.pair_id: status for status in statuses}
    created_action_link = None
    if created_pair:
        created_action_link = build_pair_action_link(created_pair)

    codes = dict.fromkeys(place.get('location_code') or '' for place in resolved_by_label.values())
    weather_by_code = {code: _location_card_weather(code) for code in codes}

    pair_cards = []
    now = utcnow()
    # 计算本地时间晚上8点的 UTC 时间
    local_deadline = datetime.combine(status_date, datetime.min.time()).replace(hour=20)
    deadline = local_datetime_to_utc(local_deadline)

    action_links = build_pair_action_links(current_user.id, pair_ids)
    for pair in pairs:
        action_link = action_links.get(pair.id)
        if action_link is None:
            continue
        status = status_map.get(pair.id)

        label = (pair.location_query or pair.community_code or '').strip()
        resolved = resolved_by_label[label]
        code = resolved.get('location_code') or ''
        display_name = resolved.get('display_name') or label or code
        weather = weather_by_code[code]

        confirmed = bool(status and status.confirmed_at)
        is_overdue = bool(now >= deadline and not confirmed)
        relay_stage = status.relay_stage if status else None
        relay_stage_label = None
        if relay_stage and relay_stage != 'none':
            relay_stage_label = RELAY_STAGE_LABELS.get(relay_stage, '待核对')
        member = member_map.get(pair.member_id) if getattr(pair, 'member_id', None) else None
        window = None if resolved.get('provider') in ('fallback', 'negative') else weather.get('share_window')
        reminder = _reminder_content(
            pair, action_link, window, weather=weather,
            member=member, alert_kind=weather['alert_kind'], risk_label=weather['risk_label'],
        )
        pair_cards.append({
            'pair': pair,
            'status': status,
            'confirmed': confirmed,
            'confirmed_at_local_display': _care_time(status.confirmed_at, same_day=status_date) if confirmed else None,
            **weather,
            'location_display': display_name,
            'elder_name': (member.name if member else None),
            'member_id': member.id if member else None,
            'action_link': action_link,
            **reminder,
            'help_flag': bool(status and status.help_flag),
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
        'created_entry': _reminder_entry(created_pair, created_action_link) if created_pair else None,
        'pairs': pairs,
        # 只调整当前页的展示顺序，不改变稳定分页和绑定归属。
        'pair_cards': sorted(pair_cards, key=lambda card: not card['help_flag']),
        'status_map': status_map,
        'communities': communities,
        'family_members': family_members,
        'status_date': status_date,
        'care_timezone': _care_timezone(),
        'relay_buttons': _RELAY_BUTTONS,
        'deadline_ms': int(deadline.timestamp() * 1000),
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


def _submit_pair_form(return_endpoint, failure_log):
    """处理网页绑定表单，结果返回提交入口对应的页面。"""
    location_query = sanitize_input(request.form.get('location_query'), max_length=200)
    if not location_query:
        # 旧表单使用社区字段，保留其原有长度上限。
        location_query = sanitize_input(request.form.get('community_code'), max_length=100)
    location_query = (location_query or '').strip()
    if not location_query:
        flash('请填写老人所在的县、市或乡镇。', 'error')
        return redirect(url_for(return_endpoint))

    member_id = request.form.get('member_id', type=int)
    if member_id:
        member = FamilyMember.query.filter_by(id=member_id, user_id=current_user.id).first()
        if not member:
            member_id = None

    try:
        pair = _create_pair(location_query, member_id=member_id)
    except ResourceLimitError as exc:
        flash(str(exc), 'error')
    except Exception as exc:
        logger.warning("%s，异常类型=%s", failure_log, type(exc).__name__)
        flash('创建失败，请检查输入后重试。', 'error')
    else:
        return redirect(url_for(return_endpoint, created=pair.id))
    return redirect(url_for(return_endpoint))


def _render_pair_management(*, caregiver_mode):
    """只在本人请求对应的新建页且页面生成成功后，消费一次性提示。"""
    created_id = request.args.get('created', type=int)
    requested = created_id and session.get('created_pair_id') == created_id
    created_pair = None
    if requested:
        created_pair = Pair.query.filter_by(id=created_id, caregiver_id=current_user.id).first()

    context = _build_pair_management_context(created_pair=created_pair, caregiver_mode=caregiver_mode)
    page = render_template('pair_management.html', **context)
    if requested:
        session.pop('created_pair_id', None)
    return page


def pair_management():
    """照护绑定管理"""
    if is_guest_user(current_user):
        flash('游客模式只能先看看。注册或登录家庭账号后，就能添加老人。', 'error')
        return redirect(url_for('user.user_dashboard'))

    if request.method == 'POST':
        return _submit_pair_form('user.pair_management', '创建绑定失败')

    return _render_pair_management(caregiver_mode=False)


def caregiver_dashboard():
    """照护人工作台"""
    if not _require_roles('caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式下请先体验家庭照护。', 'error')
        return redirect(url_for('user.user_dashboard'))

    return _render_pair_management(caregiver_mode=True)


def caregiver_pair_create():
    """照护人创建绑定短码"""
    if is_guest_user(current_user):
        flash('游客模式不能添加老人。', 'error')
        return redirect(url_for('user.caregiver_dashboard'))

    return _submit_pair_form('user.caregiver_dashboard', '照护端创建绑定失败')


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
    status_today = find_daily_status(pair.id, status_date)
    recent_statuses = DailyStatus.query.filter(
        DailyStatus.pair_id == pair.id,
        DailyStatus.status_date.between(status_date - timedelta(days=6), status_date),
    ).order_by(DailyStatus.status_date.desc()).all()
    recent_series = recent_pair_series(pair.id, days=7)
    debrief_today = None
    own_active_pair = pair.status == 'active' and pair.caregiver_id == current_user.id
    if own_active_pair and status_today and status_today.debrief_optin is True:
        # 当日只取最后一次共享的答复。管理员不能凭角色读取其他家庭的答案。
        record = Debrief.query.filter_by(
            pair_id=pair.id, date=status_date,
        ).order_by(Debrief.id.desc()).first()
        debrief_today = visible_debrief(record, status_today)
    snapshot = community_snapshot(pair.community_code, status_date)
    # 详情页只传关系编号，避免把私信短码和专属令牌留在模板页网址里。
    wechat_template_url = (
        url_for('user.caregiver_wechat_template', pair_id=pair.id)
        if pair.status == 'active' else None
    )
    actions_today = safe_json_loads(status_today.caregiver_actions, []) if status_today else []
    if not isinstance(actions_today, list):
        actions_today = []
    help_note = None
    if own_active_pair and status_today and status_today.help_flag and status_today.caregiver_note in HELP_NOTE_OPTIONS:
        help_note = status_today.caregiver_note

    return render_template(
        'caregiver_pair_detail.html',
        pair=pair,
        status_today=status_today,
        recent_statuses=recent_statuses,
        recent_series=recent_series,
        debrief_today=debrief_today,
        help_note=help_note,
        care_timezone=_care_timezone(),
        care_time=_care_time,
        relay_labels=RELAY_STAGE_LABELS,
        relay_buttons=_RELAY_BUTTONS,
        community_snapshot=snapshot,
        status_date=status_date,
        wechat_template_url=wechat_template_url,
        action_options=CARE_ACTION_OPTIONS,
        actions_today=actions_today,
        confirmed_at_local_display=(
            _care_time(status_today.confirmed_at, same_day=status_date)
            if status_today and status_today.confirmed_at else None
        ),
    )


def _initial_pair_risk(pair):
    location = normalize_location_name(pair.location_query or pair.community_code)
    _, _, risk_label = load_heat_risk(location)
    return risk_label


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

    actions = _care_form_actions(pair)
    if actions is None:
        flash('没能保存。请只勾选页面上列出的事项。', 'error')
        return redirect(url_for('user.caregiver_pair_detail', pair_id=pair_id))

    status, created = get_or_create_daily_status(pair, today_local(), load_initial_risk=_initial_pair_risk)
    weather_waiting = created and status.risk_level is None

    status.caregiver_actions = json_or_none(actions)
    event_refs = pair_event_references(pair, user_id=current_user.id)
    db.session.commit()
    log_usage_event(
        'feedback_submitted',
        **event_refs,
        source='web',
        meta={'caregiver_actions_count': len(actions), 'has_note': False},
    )
    if weather_waiting:
        flash('行动记录已保存。天气暂时查不到，请另查当地天气和预警。', 'warning')
    else:
        flash('行动记录已保存。', 'success')
    return redirect(url_for('user.caregiver_pair_detail', pair_id=pair.id))


def caregiver_wechat_template():
    """只用当前用户有权打开的记录重新生成提醒，不信任地址栏里的令牌、地点。"""
    if not _require_roles('caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        return redirect(url_for('user.user_dashboard'))

    query = Pair.query.filter_by(status='active')
    if getattr(current_user, 'role', None) != 'admin':
        query = query.filter_by(caregiver_id=current_user.id)
    if 'pair_id' in request.args:
        pair_id = request.args.get('pair_id', type=int)
        if pair_id is None or not 0 < pair_id < 2 ** 63:
            abort(404)
        query = query.filter_by(id=pair_id)
    else:
        # 兼容旧页面发出的短码地址，始终以有权限访问的关联记录为准。
        code = request.args.get('short_code', '')
        if not (code.isascii() and code.isdigit() and len(code) in (6, 8)):
            abort(404)
        query = query.filter_by(short_code=code)
    pair = query.first_or_404()
    action_link = build_pair_action_link(pair)
    db.session.commit()
    member = (FamilyMember.query.with_entities(FamilyMember.relation).filter_by(
        id=pair.member_id, user_id=pair.caregiver_id).first() if pair.member_id else None)
    weather, risk_label = None, None
    label = (pair.location_query or pair.community_code or '').strip()
    resolved = resolve_location(label, user_id=current_user.id) if label else {}
    location = resolved.get('location_code')
    if location and resolved.get('provider') not in ('fallback', 'negative'):
        weather, _, risk_label = load_heat_risk(location, tolerate_cache_failure=True)
    window = sharing_window(weather) if risk_label is not None else None
    reminder = _reminder_content(
        pair, action_link, window, member=member, risk_label=risk_label,
        actions=action_plan(risk_label) if window else (),
    )
    return render_template(
        'caregiver_wechat_template.html',
        **reminder,
    )


def _handle_pair_escalate(pair_id, redirect_url, target_stage=None):
    if is_guest_user(current_user):
        flash('游客模式不能记录下一步联系谁。', 'error')
        return redirect(url_for('user.user_dashboard'))

    query = Pair.query.filter_by(id=pair_id)
    if getattr(current_user, 'role', None) != 'admin':
        query = query.filter_by(caregiver_id=current_user.id)
    pair = query.first_or_404()

    status_date = today_local()
    status, _ = get_or_create_daily_status(pair, status_date, load_initial_risk=_initial_pair_risk)

    stages = RELAY_STAGE_ORDER
    current_stage = status.relay_stage or 'none'
    # 避免重复点击或跨日后按旧页面的文案记录了另一个步骤。旧客户端没有快照。
    snapshot = request.form.getlist('relay_snapshot')
    if snapshot and snapshot != [f'{status_date.isoformat()}:{current_stage}']:
        flash('跟进记录已变化，请刷新页面，核对下一步要联系谁。', 'info')
        return redirect(redirect_url)
    if target_stage:
        if target_stage not in stages:
            flash('没有这个选项，请刷新后再试。', 'error')
            return redirect(redirect_url)
        if relay_stage_rank(current_stage) >= relay_stage_rank(target_stage):
            message, category = '这一步已经记过了，请核对现在的跟进记录。', 'info'
        else:
            status.relay_stage = target_stage
            message, category = _handoff_message(target_stage), 'success'
    else:
        try:
            next_index = stages.index(current_stage) + 1
        except ValueError:
            next_index = 1
        if next_index >= len(stages):
            message, category = '已经记到最后一步。需要紧急帮助，请直接打电话。', 'info'
        else:
            next_stage = stages[next_index]
            status.relay_stage = next_stage
            message, category = _handoff_message(next_stage), 'success'
    db.session.commit()
    flash(message, category)
    refresh_community_daily(pair.community_code, status_date)
    return redirect(redirect_url)


def pair_escalate(pair_id):
    """升级链推进"""
    return _handle_pair_escalate(pair_id, url_for('user.pair_management'))


def pair_backup_contact(pair_id):
    """记下下一步要联系备选联系人"""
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

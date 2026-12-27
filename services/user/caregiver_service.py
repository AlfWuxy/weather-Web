# -*- coding: utf-8 -*-
"""Caregiver-related routes and helpers."""
import logging
import math
from datetime import datetime, timedelta

from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user

from core.action_codes import HELP_NOTE_OPTIONS, visible_debrief
from core.db_models import Community, DailyStatus, Debrief, FamilyMember, Pair
from core.extensions import db
from core.guest import is_guest_user
from core.time_utils import (
    local_datetime_to_utc,
    today_local,
    utc_to_local_datetime,
    utcnow,
)
from core.weather import (
    get_consecutive_hot_days,
    get_weather_with_cache,
    is_heat_action_weather_ready,
    normalize_location_name,
)
from core.usage import log_usage_event
from services.care_action_service import (
    ELDER_ACTION_LABELS,
    get_or_create_daily_status,
    is_effective_confirmation,
)
from services.family_reminders import sharing_window
from services.heat_action_service import HeatActionService
from services.heat_risk_labels import heat_risk_label
from services.location_resolver import resolve_location
from core.resource_budget import ResourceLimitError, setting
from services.user.owner_write_guard import OwnerInactiveError, owner_write_guard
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
    _require_roles,
)
from ._helpers import (
    _build_caregiver_message,
    _reminder_entry,
    _build_community_snapshot,
    _build_recent_series,
    _refresh_community_daily
)

logger = logging.getLogger(__name__)


def get_bootstrap_payload():
    """延迟导入县级快照服务，避免 services.user 包初始化形成循环依赖。"""
    from services.miniprogram_service import get_bootstrap_payload as load_payload

    return load_payload()


_REQUIRED_HEAT_WEATHER_FIELDS = (
    'temperature',
    'temperature_max',
    'temperature_min',
    'humidity',
)
_WEATHER_WAITING_LABEL = '天气更新中'
_UNKNOWN_ELDER_ACTION_LABEL = '其他自护行动（旧版本记录）'


def _require_care_role():
    """照护域只接受家庭照护角色，避免社区账号跨域读写。"""
    return _require_roles(*CARE_ROLES)


def _configured_location_suggestions():
    """读取地点建议，不把配置坐标写入社区主数据。"""
    configured = current_app.config.get('COMMUNITY_COORDS_GCJ') or {}
    if not isinstance(configured, dict):
        return []
    return list(configured)


def _build_elder_action_labels(value):
    """把老人自报行动映射为安全展示文案，不回显未知原始值。"""
    parsed = safe_json_loads(value, [])
    if not isinstance(parsed, list):
        return []
    labels = []
    for item in parsed[:20]:
        if not isinstance(item, str) or not item.strip():
            continue
        label = ELDER_ACTION_LABELS.get(item.strip(), _UNKNOWN_ELDER_ACTION_LABEL)
        if label not in labels:
            labels.append(label)
    return labels


def _heat_weather_available(weather_data):
    """基础温湿热行动接受新鲜可信的和风或 Open-Meteo 实况。"""
    if not is_heat_action_weather_ready(weather_data):
        return False
    for field in _REQUIRED_HEAT_WEATHER_FIELDS:
        try:
            value = float(weather_data.get(field))
        except (AttributeError, TypeError, ValueError):
            return False
        if not math.isfinite(value):
            return False
    return True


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


def _load_heat_risk(location):
    """读取真实天气并计算热风险；任一步失败都返回不可用状态。"""
    weather_data, _ = get_weather_with_cache(location)
    if not _heat_weather_available(weather_data):
        return weather_data, None, None
    try:
        consecutive_hot_days = get_consecutive_hot_days(
            location,
            today_max=weather_data.get('temperature_max')
        )
        heat_result = HeatActionService().calculate_heat_risk(
            weather_data,
            consecutive_hot_days=consecutive_hot_days
        )
    except Exception:
        logger.warning("真实天气热风险计算失败，已停止输出结论", exc_info=True)
        return weather_data, None, None
    risk_label = heat_risk_label(heat_result)
    return weather_data, heat_result if risk_label else None, risk_label


def _load_daily_risk_snapshot():
    """只接受一份带 ID 的新鲜真实都昌县快照用于日度峰值。"""
    try:
        snapshot = get_bootstrap_payload()
    except Exception:
        logger.warning("读取县级天气快照失败，日度风险保持不变", exc_info=True)
        return None
    if not isinstance(snapshot, dict):
        return None

    snapshot_id = str(snapshot.get('snapshot_id') or '').strip()
    current = snapshot.get('current')
    risk = snapshot.get('risk')
    if (
        not snapshot_id
        or snapshot.get('available') is not True
        or snapshot.get('stale') is not False
        or not _heat_weather_available(current)
        or not isinstance(risk, dict)
        or risk.get('available') is not True
    ):
        return None

    risk_level = str(risk.get('level') or '').strip()
    if risk_level not in set(HEAT_RISK_LABELS.values()):
        return None
    return {
        'snapshot_id': snapshot_id,
        'risk_level': risk_level,
    }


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
                'location_scope': 'duchang_county',
                'community_code_length': len(community_code),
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

    owner_user_id = int(current_user.id)
    with owner_write_guard(owner_user_id):
        # member_id 只能在 owner 锁内重新解析，避免成员删除后的陈旧关联。
        if member_id and FamilyMember.query.filter_by(
            id=member_id,
            user_id=owner_user_id,
        ).first() is None:
            member_id = None
        pair = _create_pair_record(
            caregiver_id=owner_user_id,
            location_query=location_query,
            member_id=member_id,
            flush=True
        )
        pair_id = int(pair.id)
        db.session.commit()
    # one-time banner
    session['created_pair_id'] = pair_id
    log_usage_event(
        'pair_created',
        user_id=owner_user_id,
        pair_id=pair_id,
        member_id=member_id,
        source='web',
        meta={'location_query': location_query},
    )
    # 锁外只返回稳定标量，避免账号注销后继续访问已被清理的 ORM 对象。
    return pair_id


def _active_pair_for_actor(pair_id, actor_user_id, actor_role):
    """按当前操作者权限读取 active Pair；写入前后均调用一次。"""
    query = Pair.query.filter_by(id=pair_id, status='active')
    if actor_role != 'admin':
        query = query.filter_by(caregiver_id=actor_user_id)
    return query.first_or_404()


def _load_created_pair():
    created_pair = None
    created_id = request.args.get('created', type=int)
    if created_id and session.get('created_pair_id') == created_id:
        created_pair = Pair.query.filter_by(
            id=created_id,
            caregiver_id=current_user.id,
            status='active',
        ).first()
        session.pop('created_pair_id', None)
    return created_pair


def _build_active_pair_action_links(owner_user_id, pair_ids):
    """在 owner 守卫内仅为当前 active Pair 创建或复用行动令牌。"""
    normalized_ids = sorted({int(pair_id) for pair_id in pair_ids if pair_id})
    if not normalized_ids:
        return {}
    links = {}
    with owner_write_guard(owner_user_id):
        pairs = db.session.execute(
            db.select(Pair)
            .where(
                Pair.id.in_(normalized_ids),
                Pair.caregiver_id == owner_user_id,
                Pair.status == 'active',
            )
            .order_by(Pair.id)
            .execution_options(populate_existing=True)
        ).scalars().all()
        for pair in pairs:
            links[pair.id] = _build_pair_action_link(pair)
        db.session.commit()
    return links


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


def _build_pair_management_context(caregiver_mode=False):
    created_pair = _load_created_pair()
    status_date = today_local()
    page_size = min(50, max(1, setting("PAIR_LIST_PAGE_SIZE", 20)))
    page = max(1, min(request.args.get("page", 1, type=int), 10000))
    pairs = Pair.query.filter_by(
        caregiver_id=current_user.id,
        status='active',
    ).order_by(Pair.created_at.desc(), Pair.id.desc()).offset((page - 1) * page_size).limit(page_size + 1).all()
    has_more = len(pairs) > page_size
    pairs = pairs[:page_size]
    # 在 owner/token 写入前解析地点，跨请求预算使用独立短事务。
    resolved_by_label = {}
    for pair in pairs:
        label = (pair.location_query or pair.community_code or '').strip()
        if label not in resolved_by_label:
            resolved_by_label[label] = resolve_location(label, user_id=current_user.id)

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
        status_map = {status.pair_id: status for status in statuses}
    action_links = (
        {}
        if current_app.config.get('WECHAT_FORMAL_RUNTIME')
        else _build_active_pair_action_links(int(current_user.id), pair_ids)
    )
    created_action_link = action_links.get(created_pair.id) if created_pair else None

    # Resolve per-location once (supports arbitrary CN input via AMap)
    location_meta = {}
    weather_by_code = {}
    if pairs:
        for pair in pairs:
            label = (pair.location_query or pair.community_code or '').strip()
            resolved = resolved_by_label[label]
            code = resolved.get('location_code') or ''
            if not code:
                continue
            if code not in location_meta:
                location_meta[code] = resolved
        for code in list(location_meta.keys()):
            try:
                weather_data, _ = get_weather_with_cache(code)
                weather_by_code[code] = weather_data or {}
            except Exception as exc:
                weather_by_code[code] = {}
                logger.warning("加载天气缓存失败，异常类型=%s", type(exc).__name__)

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

    heat_service = HeatActionService()

    for pair in pairs:
        status = status_map.get(pair.id)

        label = (pair.location_query or pair.community_code or '').strip()
        resolved = resolved_by_label[label]
        code = resolved.get('location_code') or ''
        display_name = resolved.get('display_name') or label or code
        weather_data = weather_by_code.get(code, {}) if code else {}

        weather_available = _heat_weather_available(weather_data)
        risk_label = _WEATHER_WAITING_LABEL
        heat_result = {}
        if weather_available:
            try:
                consecutive_hot_days = get_consecutive_hot_days(
                    code or normalize_location_name(pair.community_code),
                    today_max=weather_data.get('temperature_max')
                )
                heat_result = heat_service.calculate_heat_risk(
                    weather_data,
                    consecutive_hot_days=consecutive_hot_days
                )
                risk_label = heat_risk_label(heat_result)
                if risk_label is None:
                    weather_available = False
                    heat_result = {}
                    risk_label = _WEATHER_WAITING_LABEL
            except Exception:
                weather_available = False
                heat_result = {}
                risk_label = _WEATHER_WAITING_LABEL
                logger.warning("真实天气热风险计算失败，已停止输出结论", exc_info=True)

        # Pilot alert label (heat/cold threshold)
        alert_kind = None
        alert_label = '天气待更新'
        if weather_available:
            tmax = weather_data.get('temperature_max')
            tmin = weather_data.get('temperature_min')
            if tmax is not None and float(tmax) >= 35:
                alert_kind = 'heat'
                alert_label = f'站内高温提醒（{float(tmax):.0f}°C）'
            elif tmin is not None and float(tmin) <= 5:
                alert_kind = 'cold'
                alert_label = f'站内低温提醒（{float(tmin):.0f}°C）'
            else:
                alert_label = '未触发站内高低温提醒'

        confirmed = is_effective_confirmation(status)
        is_overdue = bool(now >= deadline and not confirmed)
        relay_stage = status.relay_stage if status else None
        relay_stage_label = None
        if relay_stage and relay_stage != 'none':
            relay_stage_label = RELAY_STAGE_LABELS.get(relay_stage, '待核对')
        member = member_map.get(pair.member_id) if getattr(pair, 'member_id', None) else None
        action_link = action_links.get(pair.id)
        shareable = weather_available and resolved.get('provider') not in ('fallback', 'negative')
        reminder = _reminder_content(
            pair, action_link, sharing_window(weather_data) if shareable else None,
            weather=weather_data, member=member, alert_kind=alert_kind, risk_label=risk_label,
        )
        pair_cards.append({
            'pair': pair,
            'status': status,
            'confirmed': confirmed,
            'confirmed_at_local_display': _care_time(status.confirmed_at, same_day=status_date) if confirmed else None,
            'risk_label': risk_label,
            'heat_result': heat_result,
            'weather_available': weather_available,
            'alert_kind': alert_kind,
            'alert_label': alert_label,
            'location_display': display_name,
            'temperature_max': weather_data.get('temperature_max') if weather_available else None,
            'temperature_min': weather_data.get('temperature_min') if weather_available else None,
            'elder_name': (member.name if member else None),
            'action_link': action_link,
            **reminder,
            'help_flag': bool(status and status.help_flag),
            'is_overdue': is_overdue,
            'relay_stage': relay_stage,
            'relay_stage_label': relay_stage_label
        })

    wxpusher_feature_enabled = bool(
        current_app.config.get('FEATURE_WXPUSHER', False)
    )
    push_channel_ready = bool(
        wxpusher_feature_enabled
        and (current_app.config.get('WXPUSHER_APP_TOKEN') or '').strip()
    )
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
        'wxpusher_feature_enabled': wxpusher_feature_enabled,
        'push_channel_ready': push_channel_ready,
        'pair_page': page,
        'pair_has_more': has_more,
        'location_suggestions': _configured_location_suggestions(),
        'pair_detail_endpoint': 'user.caregiver_pair_detail',
    }

    if caregiver_mode:
        context.update({
            'pair_create_action': url_for('user.caregiver_pair_create'),
            'pair_escalate_action': url_for('user.caregiver_relay_escalate'),
            'pair_escalate_requires_id': True,
            'pair_backup_action': url_for('user.caregiver_relay_backup'),
            'pair_backup_requires_id': True,
        })

    return context


def pair_management():
    """照护绑定管理"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式只能先看看。注册或登录家庭账号后，就能添加老人。', 'error')
        return redirect(url_for('user.user_dashboard'))

    if request.method == 'POST':
        location_query = sanitize_input(request.form.get('location_query'), max_length=200)
        if not location_query:
            # backward-compatible name
            location_query = sanitize_input(request.form.get('community_code'), max_length=100)
        location_query = (location_query or '').strip()
        if not location_query:
            flash('请填写老人所在的县、市或乡镇。', 'error')
            return redirect(url_for('user.pair_management'))

        member_id = request.form.get('member_id')
        try:
            member_id = int(member_id) if member_id and str(member_id).strip() else None
        except (TypeError, ValueError):
            member_id = None
        try:
            pair_id = _create_pair(location_query, member_id=member_id)
        except ResourceLimitError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('user.pair_management'))
        except OwnerInactiveError:
            flash('账号已失效，请重新登录。', 'error')
            return redirect(url_for('public.login'))
        except Exception as exc:
            logger.warning(
                "创建绑定失败(owner_user_id=%s 异常类型=%s)",
                getattr(current_user, 'id', None),
                type(exc).__name__,
            )
            flash('创建失败，请检查输入后重试。', 'error')
            return redirect(url_for('user.pair_management'))
        return redirect(url_for('user.pair_management', created=pair_id))

    context = _build_pair_management_context()
    return render_template('pair_management.html', **context)


def caregiver_dashboard():
    """兼容旧书签并统一转向家庭照护工作台。"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式下请先体验家庭照护。', 'error')
        return redirect(url_for('user.user_dashboard'))

    return redirect(url_for('user.pair_management'))


def caregiver_pair_create():
    """照护人创建绑定短码"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式不能添加老人。', 'error')
        return redirect(url_for('user.user_dashboard'))

    location_query = sanitize_input(request.form.get('location_query'), max_length=200)
    if not location_query:
        location_query = sanitize_input(request.form.get('community_code'), max_length=100)
    location_query = (location_query or '').strip()
    if not location_query:
        flash('请填写老人所在的县、市或乡镇。', 'error')
        return redirect(url_for('user.pair_management'))

    member_id = request.form.get('member_id')
    try:
        member_id = int(member_id) if member_id and str(member_id).strip() else None
    except (TypeError, ValueError):
        member_id = None
    try:
        pair_id = _create_pair(location_query, member_id=member_id)
    except ResourceLimitError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('user.pair_management'))
    except OwnerInactiveError:
        flash('账号已失效，请重新登录。', 'error')
        return redirect(url_for('public.login'))
    except Exception as exc:
        logger.warning(
            "照护端创建绑定失败(owner_user_id=%s 异常类型=%s)",
            getattr(current_user, 'id', None),
            type(exc).__name__,
        )
        flash('创建失败，请检查输入后重试。', 'error')
        return redirect(url_for('user.pair_management'))
    return redirect(url_for('user.pair_management', created=pair_id))


def caregiver_pair_detail(pair_id):
    """照护关系详情"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法查看详情', 'error')
        return redirect(url_for('user.user_dashboard'))

    query = Pair.query.filter_by(id=pair_id)
    if getattr(current_user, 'role', None) != 'admin':
        query = query.filter_by(caregiver_id=current_user.id)
    pair = query.first_or_404()
    action_link = None
    if pair.status == 'active' and not current_app.config.get('WECHAT_FORMAL_RUNTIME'):
        action_link = _build_active_pair_action_links(
            int(pair.caregiver_id),
            [pair.id],
        ).get(pair.id)
        # owner 守卫会结束旧读事务，重新加载详情快照。
        pair = query.first_or_404()

    status_date = today_local()
    status_today = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
    recent_statuses = DailyStatus.query.filter(
        DailyStatus.pair_id == pair.id,
        DailyStatus.status_date.between(status_date - timedelta(days=6), status_date),
    ).order_by(DailyStatus.status_date.desc()).all()
    recent_series = _build_recent_series(pair.id, days=7)
    debrief_today = None
    own_active_pair = pair.status == 'active' and pair.caregiver_id == current_user.id
    if own_active_pair and status_today and status_today.debrief_optin is True:
        # 当日只取最后一次共享的答复。管理员不能凭角色读取其他家庭的答案。
        record = Debrief.query.filter_by(
            pair_id=pair.id, date=status_date, owner_user_id=pair.caregiver_id, origin_pair_id=pair.id,
        ).order_by(Debrief.id.desc()).first()
        debrief_today = visible_debrief(record, status_today)
    community_snapshot = _build_community_snapshot(pair.community_code, status_date)
    # 详情页只传关系编号，避免把私信短码和专属令牌留在模板页网址里。
    wechat_template_url = (
        url_for('user.caregiver_wechat_template', pair_id=pair.id)
        if pair.status == 'active' else None
    )
    actions_today = safe_json_loads(status_today.caregiver_actions, []) if status_today else []
    if not isinstance(actions_today, list):
        actions_today = []
    elder_actions_today = (
        _build_elder_action_labels(status_today.elder_actions)
        if is_effective_confirmation(status_today)
        else []
    )
    help_note = None
    if own_active_pair and status_today and status_today.help_flag and status_today.caregiver_note in HELP_NOTE_OPTIONS:
        help_note = status_today.caregiver_note

    return render_template(
        'caregiver_pair_detail.html',
        pair=pair,
        action_link=action_link,
        status_today=status_today,
        recent_statuses=recent_statuses,
        recent_series=recent_series,
        debrief_today=debrief_today,
        help_note=help_note,
        care_timezone=_care_timezone(),
        care_time=_care_time,
        relay_labels=RELAY_STAGE_LABELS,
        relay_buttons=_RELAY_BUTTONS,
        community_snapshot=community_snapshot,
        status_date=status_date,
        wechat_template_url=wechat_template_url,
        action_options=CARE_ACTION_OPTIONS,
        actions_today=actions_today,
        elder_actions_today=elder_actions_today,
        confirmed_at_local_display=(
            _care_time(status_today.confirmed_at, same_day=status_date)
            if is_effective_confirmation(status_today) else None
        ),
        is_effective_confirmation=is_effective_confirmation,
    )


def caregiver_action_log(pair_id):
    """照护行动记录"""
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式无法记录行动', 'error')
        return redirect(url_for('user.user_dashboard'))

    actor_user_id = int(current_user.id)
    actor_role = getattr(current_user, 'role', None)
    initial_pair = _active_pair_for_actor(pair_id, actor_user_id, actor_role)
    owner_user_id = int(initial_pair.caregiver_id)
    status_date = today_local()
    actions = _care_form_actions(initial_pair)
    if actions is None:
        flash('没能保存。请只勾选页面上列出的事项。', 'error')
        return redirect(url_for('user.caregiver_pair_detail', pair_id=pair_id))

    prepared_risk_snapshot = _load_daily_risk_snapshot()

    weather_waiting = False
    try:
        with owner_write_guard(owner_user_id):
            pair = _active_pair_for_actor(pair_id, actor_user_id, actor_role)
            risk_label = (
                prepared_risk_snapshot.get('risk_level')
                if prepared_risk_snapshot
                else None
            )
            weather_waiting = risk_label is None
            status = get_or_create_daily_status(
                pair,
                status_date,
                risk_level=risk_label,
            )
            status.caregiver_actions = json_or_none(actions)
            logged_pair_id = int(pair.id)
            logged_member_id = pair.member_id
            db.session.commit()
    except OwnerInactiveError:
        if actor_user_id == owner_user_id:
            flash('账号已失效，请重新登录。', 'error')
            return redirect(url_for('public.login'))
        flash('照护关系所属账号已失效，无法记录行动。', 'error')
        return redirect(url_for('user.caregiver_dashboard'))
    except (OSError, RuntimeError, ValueError):
        db.session.rollback()
        logger.exception('照护行动授权锁不可用，记录未保存')
        flash('行动记录暂时无法保存，请稍后重试。', 'error')
        return redirect(url_for('user.caregiver_pair_detail', pair_id=pair_id))
    usage_meta = {
        'caregiver_actions_count': len(actions),
        'has_note': False,
    }
    if prepared_risk_snapshot:
        usage_meta['snapshot_id'] = prepared_risk_snapshot['snapshot_id']
    log_usage_event(
        'feedback_submitted',
        user_id=actor_user_id,
        pair_id=logged_pair_id,
        member_id=logged_member_id,
        source='web',
        meta=usage_meta,
    )
    if weather_waiting:
        flash('行动记录已保存。天气暂时查不到，请另查当地天气和预警。', 'warning')
    else:
        flash('行动记录已保存。', 'success')
    return redirect(url_for('user.caregiver_pair_detail', pair_id=logged_pair_id))


def caregiver_wechat_template():
    """只用当前用户有权打开的记录重新生成提醒，不信任地址栏里的令牌、地点。"""
    if not _require_care_role():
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
    formal_action_handoff = bool(current_app.config.get('WECHAT_FORMAL_RUNTIME'))
    action_link = None
    if not formal_action_handoff:
        action_link = _build_active_pair_action_links(int(pair.caregiver_id), [pair.id]).get(pair.id)
        pair = query.first_or_404()
    member = (FamilyMember.query.with_entities(FamilyMember.relation).filter_by(
        id=pair.member_id, user_id=pair.caregiver_id).first()
              if pair.member_id else None)
    weather, risk_label = None, None
    label = (pair.location_query or pair.community_code or '').strip()
    resolved = resolve_location(label, user_id=current_user.id) if label else {}
    location = resolved.get('location_code')
    if location and resolved.get('provider') not in ('fallback', 'negative'):
        weather, _, risk_label = _load_heat_risk(location)
    window = sharing_window(weather) if risk_label is not None else None
    reminder = _reminder_content(
        pair, action_link, window, member=member, risk_label=risk_label,
        actions=_action_plan(risk_label) if window else (),
    )
    return render_template(
        'caregiver_wechat_template.html',
        **reminder,
    )


def _handle_pair_escalate(pair_id, redirect_url, target_stage=None):
    if not _require_care_role():
        return redirect(url_for('user.user_dashboard'))
    if is_guest_user(current_user):
        flash('游客模式不能记录下一步联系谁。', 'error')
        return redirect(url_for('user.user_dashboard'))

    if target_stage and target_stage not in RELAY_STAGE_ORDER:
        flash('没有这个选项，请刷新后再试。', 'error')
        return redirect(redirect_url)

    actor_user_id = int(current_user.id)
    actor_role = getattr(current_user, 'role', None)
    initial_pair = _active_pair_for_actor(pair_id, actor_user_id, actor_role)
    owner_user_id = int(initial_pair.caregiver_id)
    status_date = today_local()
    prepared_risk_snapshot = _load_daily_risk_snapshot()

    try:
        with owner_write_guard(owner_user_id):
            pair = _active_pair_for_actor(pair_id, actor_user_id, actor_role)
            risk_label = (
                prepared_risk_snapshot.get('risk_level')
                if prepared_risk_snapshot
                else None
            )
            status = get_or_create_daily_status(
                pair,
                status_date,
                risk_level=risk_label,
            )

            stages = RELAY_STAGE_ORDER
            current_stage = status.relay_stage or 'none'
            # 避免重复点击或跨日后按旧页面的文案记录了另一个步骤。旧客户端没有快照。
            snapshot = request.form.getlist('relay_snapshot')
            if snapshot and snapshot != [f'{status_date.isoformat()}:{current_stage}']:
                flash('跟进记录已变化，请刷新页面，核对下一步要联系谁。', 'info')
                return redirect(redirect_url)
            if target_stage:
                if _relay_stage_rank(current_stage) >= _relay_stage_rank(target_stage):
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
            community_code = pair.community_code
            db.session.commit()
    except OwnerInactiveError:
        if actor_user_id == owner_user_id:
            flash('账号已失效，请重新登录。', 'error')
            return redirect(url_for('public.login'))
        flash('账号已失效，不能记录下一步联系谁。', 'error')
        return redirect(redirect_url)
    except (OSError, RuntimeError, ValueError):
        db.session.rollback()
        logger.exception('升级链授权锁不可用，本次升级未保存')
        flash('没能保存跟进记录，请稍后重试。', 'error')
        return redirect(redirect_url)
    flash(message, category)
    _refresh_community_daily(community_code, status_date)
    return redirect(redirect_url)


def pair_escalate(pair_id):
    """升级链推进"""
    return _handle_pair_escalate(pair_id, url_for('user.pair_management'))


def pair_backup_contact(pair_id):
    """记下下一步要联系备选联系人"""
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

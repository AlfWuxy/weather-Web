# -*- coding: utf-8 -*-
"""Community-related routes."""
import logging
from datetime import timedelta

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user

from core.db_models import Community, CoolingResource, DailyStatus, Debrief, Pair
from core.guest import is_guest_user
from core.time_utils import now_local, today_local, utcnow
from core.weather import (
    get_consecutive_hot_days,
    get_weather_with_cache,
    is_heat_action_weather_ready,
    is_qweather_production_ready,
    weather_source_label,
)
from services.action_events import help_status_index, is_open_help, pair_hash
from services.heat_action_service import HeatActionService
from utils.validators import sanitize_input

from ._common import (
    ANNOUNCE_DISCLAIMER_LINES,
    ANNOUNCE_SOURCE_LINES,
    HEAT_RISK_LABELS,
    _action_plan,
    _normalize_code,
    _require_roles,
    active_cooling_resources_query,
    filter_and_sort_cooling_resources,
)
from ._helpers import (
    _auto_escalate_overdue_statuses,
    _build_announce_message,
    _build_community_message,
    _build_community_snapshot,
    _build_outreach_suggestions,
    _build_risk_counts,
    _community_access_allowed,
    _community_pair_ids,
    _notify_community_escalation,
    _open_help_statuses,
)

logger = logging.getLogger(__name__)

_WEATHER_WAITING_LABEL = '天气更新中'


def _heat_weather_available(weather_data):
    """社区基础温湿热行动允许字段完整的 QWeather 或 Open-Meteo 实况。"""
    return is_heat_action_weather_ready(weather_data)


def _load_heat_risk(location):
    """受众名称决定是否适用，气象输入固定为县域公共点。未识别的地点不回退。"""
    from core.constants import DEFAULT_CITY_LABEL
    from core.heat_inputs import measurement
    from services.family_revision import family_weather, weather_window
    from services.reference_weather import validated_reference_weather
    from services.warning_service import reference_location

    if not reference_location(location):
        return {}, None, None
    try:
        raw, _ = get_weather_with_cache(DEFAULT_CITY_LABEL)
        # 社区实况先独立核对。仅用同源县级缓存订正日极值，不能用预报替代实况。
        checked = utcnow()
        observed = validated_reference_weather(raw, checked)
        if not observed:
            return {}, None, None
        revised = family_weather(observed, checked)
        weather_data = validated_reference_weather(revised, checked)
        weather_data.pop('_community_window', None)
        window = weather_window(weather_data, checked)
    except Exception:
        logger.warning("社区公共气象点暂不可用，暂停天气分级。")
        return {}, None, None
    # 天气报文不能为整个社区代填年龄或用药信息。
    weather_data.pop('age', None)
    weather_data.pop('has_anticholinergic', None)
    if not _heat_weather_available(weather_data):
        return weather_data, None, None
    try:
        consecutive_hot_days = get_consecutive_hot_days(
            DEFAULT_CITY_LABEL,
            today_max=weather_data.get('temperature_max'),
            weather_data=weather_data,
        )
        heat_result = HeatActionService().calculate_heat_risk(
            weather_data,
            consecutive_hot_days=consecutive_hot_days
        )
    except Exception:
        logger.warning("社区天气风险计算失败，已停止输出结论。")
        return {}, None, None
    finished = utcnow()
    if finished < checked or finished.timestamp() * 1000 >= window['until']:
        return {}, None, None
    if (not isinstance(heat_result, dict) or heat_result.get('status') not in ('ok', 'degraded')
            or heat_result.get('risk_level') not in tuple(HEAT_RISK_LABELS)
            or measurement(heat_result.get('risk_score'), 0, 100) is None):
        return weather_data, None, None
    risk_label = HEAT_RISK_LABELS.get(heat_result['risk_level'])
    weather_data['_community_window'] = window
    return weather_data, heat_result, risk_label


def _render_community_page(template, **context):
    """多社区读取可能耗时。进入模板前重读时钟，跨时限只收回天气和转发话术。"""
    from math import ceil
    from flask import make_response

    now = ceil(utcnow().timestamp() * 1000)
    for item in context.get('snapshots', [context]):
        item['neutral_message'] = '出发前请再核对当地预警和往返天气，约好接送、联系时间。需要帮助请直接联系家人或社区。'
        window = item.get('weather_window')
        if item.get('weather_available') and window and window['now'] <= now < window['until']:
            item['weather_window'] = {**window, 'now': now}
            continue
        item.update(weather_available=False, weather_window=None, risk_label=_WEATHER_WAITING_LABEL,
                    weather_source_label='暂无可用来源', reference_line='', public_share_ready=False,
                    group_message=None, message='', messages={}, actions=[], source_lines=[])
    response = make_response(render_template(template, **context))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _weather_publication_state(weather_data, risk_label):
    """本页可展示核验后的参考信息，公共传播只允许新鲜完整的和风实况。"""
    from services.reference_weather import validated_reference_weather

    verified = validated_reference_weather(weather_data, utcnow())
    source_label = weather_source_label(verified) or '暂无可用来源'
    share_ready = bool(risk_label in HEAT_RISK_LABELS.values() and is_qweather_production_ready(verified))
    return source_label, share_ready


def _reference_line(weather_data):
    """区分受众社区与公共天气点，区分观测、模型有效时间和文案生成时间。"""
    from core.heat_inputs import LOCAL, parse_stamp

    stamp = parse_stamp(weather_data.get('observed_at')) if isinstance(weather_data, dict) else None
    if not stamp:
        return ''
    kind = '模型有效时间' if weather_source_label(weather_data) == 'Open-Meteo' else '观测时间'
    return f'都昌县公共参考点，{kind} {stamp.astimezone(LOCAL):%Y-%m-%d %H:%M}（北京时间）。'


def _build_public_community_message(community_code, risk_label, resources, source_label, *,
                                    heat_result, reference_line):
    """生成带动态天气来源的社区转发文本。"""
    message = _build_community_message(community_code, risk_label, resources, heat_result=heat_result)
    return f'{message}\n{reference_line}\n天气来源：{source_label}实况。'


def _community_care_statuses(codes, day):
    """工作台和详情共用原日升级。写入或等锁后，重新确认社区归属和本轮是否已结案。"""
    def current_rows(ids, overnight_ids=()):
        return DailyStatus.query.join(Pair, Pair.id == DailyStatus.pair_id).filter(
            Pair.id.in_(ids), Pair.community_code.in_(codes), Pair.community_code == DailyStatus.community_code,
            (DailyStatus.status_date == day) | DailyStatus.id.in_(overnight_ids),
        ).order_by(DailyStatus.updated_at.desc()).populate_existing().all()

    active_ids = _community_pair_ids(codes)
    if not active_ids:
        return [], [], []
    today = current_rows(active_ids)
    overnight = _open_help_statuses(codes, active_ids, day - timedelta(days=1))
    if not today and not overnight:
        return [], [], []
    prior_ids = [item.id for item in overnight]
    _auto_escalate_overdue_statuses(today + overnight, day, notify=False)
    _notify_community_escalation(today + overnight, day)

    rows = current_rows(_community_pair_ids(codes), prior_ids)
    index = help_status_index(rows)
    opened = [s for s in rows if s.status_date <= day and is_open_help(s, index)]
    opened.sort(key=lambda item: item.status_date, reverse=True)
    return [s for s in rows if s.status_date == day], opened, [s for s in opened if s.status_date < day]


def community_dashboard():
    """社区工作台"""
    if not _require_roles('community', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    status_date = today_local()
    if getattr(current_user, 'role', None) == 'admin':
        communities = Community.query.order_by(Community.name).all()
    else:
        # P10：看板范围跟 ACL 字段，不跟可自改定位
        from services.user._helpers import _user_acl_community
        community_code = _user_acl_community(current_user)
        if not community_code:
            flash('请先由管理员设置管辖社区', 'error')
            return redirect(url_for('user.user_dashboard'))
        communities = Community.query.filter_by(name=community_code).all()

    community_codes = [comm.name for comm in communities]
    statuses_by_comm = {code: [] for code in community_codes}
    overnight_helps_by_comm = {code: [] for code in community_codes}
    resources_by_comm = {code: [] for code in community_codes}
    now = utcnow()
    if community_codes:
        statuses, _, overnight_helps = _community_care_statuses(community_codes, status_date)
        for status in statuses:
            statuses_by_comm.setdefault(status.community_code, []).append(status)
        for status in overnight_helps:
            overnight_helps_by_comm.setdefault(status.community_code, []).append(status)

        resources = active_cooling_resources_query(community_codes=community_codes).all()
        for resource in filter_and_sort_cooling_resources(resources, now=now):
            resources_by_comm.setdefault(resource.community_code, []).append(resource)

    snapshots = []
    for comm in communities:
        statuses = statuses_by_comm.get(comm.name, [])
        overnight_helps = overnight_helps_by_comm.get(comm.name, [])
        snapshot = _build_community_snapshot(
            comm.name,
            status_date,
            statuses=statuses,
            overnight_helps=overnight_helps,
        )
        risk_statuses = [
            status for status in statuses
            if status.risk_level in HEAT_RISK_LABELS.values()
        ]
        risk_counts, confirmed_counts = _build_risk_counts(risk_statuses)
        confirmed_total = sum(1 for status in statuses if status.confirmed_at)
        help_count = sum(1 for s in statuses if s.help_flag)
        overnight_help_count = len(overnight_helps)
        escalation_count = snapshot['flag_count']
        total_people = snapshot.get('total_people', 0)
        help_rate = (help_count / total_people) if total_people else 0

        weather_data, _heat_result, risk_label = _load_heat_risk(comm.name)
        source_label, public_share_ready = _weather_publication_state(weather_data, risk_label)
        reference_line = _reference_line(weather_data)
        weather_available = risk_label is not None
        if not weather_available:
            risk_label = _WEATHER_WAITING_LABEL
        resources = resources_by_comm.get(comm.name, [])
        outreach_suggestions = _build_outreach_suggestions(
            snapshot.get('total_people', 0),
            confirmed_total,
            snapshot['open_help_count'],
            escalation_count,
            snapshot.get('risk_distribution', {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0})
        )
        if overnight_help_count > 0:
            outreach_suggestions.insert(0, f'存在 {overnight_help_count} 次跨夜未闭环求助，请优先复核回访并完成闭环。')
        snapshots.append({
            'community': comm,
            **snapshot,
            'overnight_help_count': overnight_help_count,
            'risk_counts': risk_counts,
            'confirmed_counts': confirmed_counts,
            'confirmed_total': confirmed_total,
            'help_count': help_count,
            'escalation_count': escalation_count,
            'help_rate': round(help_rate, 4),
            'flag_count': escalation_count,
            'risk_label': risk_label,
            'weather_available': weather_available,
            'weather_window': weather_data.get('_community_window'),
            'weather_source_label': source_label,
            'reference_line': reference_line,
            'public_share_ready': public_share_ready,
            'outreach_suggestions': outreach_suggestions,
            'group_message': (
                _build_public_community_message(comm.name, risk_label, resources, source_label,
                                                heat_result=_heat_result, reference_line=reference_line)
                if public_share_ready else None
            )
        })

    return _render_community_page(
        'community_dashboard.html',
        snapshots=snapshots,
        status_date=status_date
    )


def community_detail(community_code):
    """社区详情"""
    if not _require_roles('community', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    community_code = _normalize_code(community_code)
    if not community_code or not _community_access_allowed(community_code):
        flash('无权访问该社区', 'error')
        return redirect(url_for('user.community_dashboard'))

    community = Community.query.filter_by(name=community_code).first_or_404()
    status_date = today_local()
    now = utcnow()
    is_admin = getattr(current_user, 'role', None) == 'admin'
    statuses, open_help_statuses, overnight_help_statuses = _community_care_statuses([community_code], status_date)
    snapshot = _build_community_snapshot(
        community_code, status_date, statuses=statuses, overnight_helps=overnight_help_statuses,
    )
    pair_map = {}
    if is_admin:
        pair_ids = {status.pair_id for status in (statuses + open_help_statuses)}
        pairs = Pair.query.filter(Pair.id.in_(pair_ids)).all() if pair_ids else []
        pair_map = {pair.id: pair for pair in pairs}

    overnight_help_items = [
        {
            'pair_hash': pair_hash(item.pair_id),
            'status_date': item.status_date,
            'risk_level': item.risk_level,
            'relay_stage': item.relay_stage or 'caregiver',
            'short_code': (pair_map.get(item.pair_id).short_code if is_admin and pair_map.get(item.pair_id) else None),
        }
        for item in overnight_help_statuses
    ]

    risk_statuses = [
        status for status in statuses
        if status.risk_level in HEAT_RISK_LABELS.values()
    ]
    risk_counts, confirmed_counts = _build_risk_counts(risk_statuses)
    confirmed_total = sum(1 for status in statuses if status.confirmed_at)
    help_count = sum(1 for s in statuses if s.help_flag)
    overnight_help_count = len(overnight_help_statuses)
    escalation_count = snapshot['flag_count']

    weather_data, _heat_result, risk_label = _load_heat_risk(community_code)
    source_label, public_share_ready = _weather_publication_state(weather_data, risk_label)
    weather_available = risk_label is not None
    if not weather_available:
        risk_label = _WEATHER_WAITING_LABEL

    debrief_total = Debrief.query.filter_by(
        community_code=community_code,
        date=status_date
    ).count()
    debrief_optin = Debrief.query.filter(
        Debrief.community_code == community_code,
        Debrief.date == status_date,
        Debrief.pair_id.isnot(None)
    ).count()
    resources = filter_and_sort_cooling_resources(
        active_cooling_resources_query(community_code=community_code).all(),
        now=now,
    )
    outreach_suggestions = _build_outreach_suggestions(
        snapshot.get('total_people', 0),
        confirmed_total,
        snapshot['open_help_count'],
        escalation_count,
        snapshot.get('risk_distribution', {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0})
    )
    if overnight_help_count > 0:
        outreach_suggestions.insert(0, f'存在 {overnight_help_count} 次跨夜未闭环求助，请优先回访确认。')

    return _render_community_page(
        'community_detail.html',
        community=community,
        snapshot=snapshot,
        statuses=statuses,
        open_help_statuses=open_help_statuses,
        overnight_help_statuses=overnight_help_statuses,
        overnight_help_items=overnight_help_items,
        overnight_help_count=overnight_help_count,
        pair_map=pair_map,
        debrief_total=debrief_total,
        debrief_optin=debrief_optin,
        resources=resources,
        risk_counts=risk_counts,
        confirmed_counts=confirmed_counts,
        confirmed_total=confirmed_total,
        help_count=help_count,
        escalation_count=escalation_count,
        risk_label=risk_label,
        weather_available=weather_available,
        weather_window=weather_data.get('_community_window'),
        reference_line=_reference_line(weather_data),
        weather_source_label=source_label,
        public_share_ready=public_share_ready,
        outreach_suggestions=outreach_suggestions,
        group_message=(
            _build_public_community_message(community_code, risk_label, resources, source_label,
                                            heat_result=_heat_result, reference_line=_reference_line(weather_data))
            if public_share_ready else None
        ),
        status_date=status_date
    )


def community_wechat(community_code):
    """社区微信模板"""
    if not _require_roles('community', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    community_code = _normalize_code(community_code)
    if not community_code or not _community_access_allowed(community_code):
        flash('无权访问该社区', 'error')
        return redirect(url_for('user.community_dashboard'))

    weather_data, _heat_result, risk_label = _load_heat_risk(community_code)
    source_label, public_share_ready = _weather_publication_state(weather_data, risk_label)
    weather_available = risk_label is not None
    actions = _action_plan(risk_label, weather_data=weather_data, heat_result=_heat_result) if weather_available else []
    resources = filter_and_sort_cooling_resources(
        active_cooling_resources_query(community_code=community_code).all(),
        now=utcnow(),
    )

    message_lines = []
    if public_share_ready:
        message_lines = [
            '【社区天气行动提醒】',
            f'社区：{community_code}',
            _reference_line(weather_data),
            f'今天的风险等级：{risk_label}',
            '今天可以做的事（不是医疗诊断或治疗建议）：'
        ]
        for item in actions:
            message_lines.append(f'- {item["title"]}：{item["detail"]}')
        if resources and 'heat' in ((_heat_result or {}).get('active_hazards') or []):
            message_lines.append('可以去的避暑地点（出发前先问清开没开门）：')
            for item in resources[:3]:
                name_line = f'- {item.name}'
                if item.address_hint:
                    name_line += f'（{item.address_hint}）'
                message_lines.append(name_line)
        message_lines.append(f'天气来源：{source_label}实况。')
        message_lines.append('如需帮助请联系社区服务人员。')

    return _render_community_page(
        'community_wechat.html',
        message='\n'.join(message_lines),
        community_code=community_code,
        reference_line=_reference_line(weather_data),
        risk_label=risk_label if weather_available else _WEATHER_WAITING_LABEL,
        weather_available=weather_available,
        weather_window=weather_data.get('_community_window'),
        weather_source_label=source_label,
        public_share_ready=public_share_ready,
        actions=actions,
        resources=resources
    )


def community_announce():
    """公共传播包生成器"""
    if not _require_roles('community', 'caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    requested_community = sanitize_input(request.args.get('community'), max_length=100)
    if not requested_community:
        # P10：默认落到 ACL 管辖村，不跟可自改定位
        from services.user._helpers import _user_acl_community
        requested_community = _user_acl_community(current_user)
    community_code = _normalize_code(requested_community)
    if not community_code or not _community_access_allowed(community_code):
        # announce 允许 caregiver，但非管理员仍只能访问所属社区。
        flash('无权访问该社区', 'error')
        if getattr(current_user, 'role', None) in ('community', 'admin'):
            return redirect(url_for('user.community_dashboard'))
        return redirect(url_for('user.user_dashboard'))

    display_location = community_code
    weather_data, _heat_result, risk_label = _load_heat_risk(community_code)
    reference_line = _reference_line(weather_data)
    source_label, public_share_ready = _weather_publication_state(weather_data, risk_label)
    weather_available = risk_label is not None
    actions = _action_plan(risk_label, weather_data=weather_data, heat_result=_heat_result) if weather_available else []
    updated_at = now_local()

    messages = {}
    if public_share_ready:
        messages = {
            'elder': _build_announce_message(
                '天气提醒｜老人版',
                display_location,
                risk_label,
                actions,
                extra_lines=[reference_line, '如有不适请及时联系家人或社区。'],
                updated_at=updated_at
            ),
            'caregiver': _build_announce_message(
                '天气提醒｜家属照护版',
                display_location,
                risk_label,
                actions,
                extra_lines=[reference_line, '请联系老人，核对出行和照护安排。'],
                updated_at=updated_at
            ),
            'community': _build_announce_message(
                '社区天气行动提醒｜社区版',
                display_location,
                risk_label,
                actions,
                extra_lines=[reference_line, '请优先关注高风险家庭与未确认对象。'],
                updated_at=updated_at
            )
        }

    return _render_community_page(
        'community_announce.html',
        messages=messages,
        location=display_location,
        reference_line=reference_line,
        risk_label=risk_label if weather_available else _WEATHER_WAITING_LABEL,
        weather_available=weather_available,
        weather_window=weather_data.get('_community_window'),
        weather_source_label=source_label,
        public_share_ready=public_share_ready,
        updated_at=updated_at,
        disclaimer_lines=ANNOUNCE_DISCLAIMER_LINES,
        source_lines=[
            f'当前天气来源：{source_label}。',
            '公开传播门：仅新鲜且字段完整的和风天气实况可生成转发内容。',
            *ANNOUNCE_SOURCE_LINES[1:],
        ]
    )


def community_risk():
    """社区目录与旧地图接口共用核验结果，不从就诊明细生成筛选项。"""
    from flask import make_response
    from core.security import _is_guest_subject
    from services.community_risk_service import get_community_service

    guest_view = not current_user.is_authenticated or is_guest_user(current_user) or _is_guest_subject()
    service = get_community_service(include_residents=not guest_view)
    communities_data = service.map_directory(include_residents=not guest_view, detail=True)
    coords_map = service.public_coordinates()
    response = make_response(render_template(
        'community_risk.html',
        communities=communities_data,
        community_coords=coords_map,
        community_data_redacted=guest_view,
        default_analysis_date=today_local().isoformat(),
        default_window_days=30,
    ))
    response.headers['Cache-Control'] = 'private, no-store'
    return response

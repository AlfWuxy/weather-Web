# -*- coding: utf-8 -*-
"""Community-related routes."""

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user

from core.community_levels import COMMUNITY_LEVEL_NOTE, community_level_legend
from core.db_models import Community, CoolingResource, DailyStatus, Debrief, MedicalRecord, Pair
from core.time_utils import now_local, today_local
from core.weather import normalize_location_name, weather_source_label
from services.care_activity import (
    AUTO_ESCALATE_STAGE,
    community_snapshot,
    dashboard_activity,
    relay_stage_rank,
)
from services.care_guidance import HEAT_RISK_LABELS, WEATHER_WAITING_LABEL, action_plan, load_heat_risk
from utils.parsers import parse_finite_number
from services.family_reminders import sharing_window
from utils.validators import sanitize_input

from ._common import (
    ANNOUNCE_DISCLAIMER_LINES,
    ANNOUNCE_SOURCE_LINES,
    _normalize_code,
    _require_roles
)
from ._helpers import (
    _build_announce_message,
    _build_community_message,
    _build_outreach_suggestions,
    _build_risk_counts,
    _community_access_allowed,
)


def _community_window(weather_data, risk_label):
    """只转发本次核实过来源、观测时间与等级的天气。"""
    if risk_label not in HEAT_RISK_LABELS.values() or not isinstance(weather_data, dict):
        return None
    source = weather_source_label(weather_data)
    if source != 'QWeather':
        return None
    window = sharing_window(weather_data)
    return {**window, 'source': source} if window else None


def community_dashboard():
    """社区工作台"""
    if not _require_roles('community', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    status_date = today_local()
    if getattr(current_user, 'role', None) == 'admin':
        communities = Community.query.order_by(Community.name).all()
    else:
        community_code = _normalize_code(getattr(current_user, 'authorized_community', None))
        if not community_code:
            flash('请联系管理员分配管辖社区', 'error')
            return redirect(url_for('user.user_dashboard'))
        communities = Community.query.filter_by(name=community_code).all()

    community_codes = [comm.name for comm in communities]
    activity = dashboard_activity(community_codes, status_date)
    resources_by_comm = {code: [] for code in community_codes}
    if community_codes:
        resources = CoolingResource.query.filter(
            CoolingResource.community_code.in_(community_codes),
            CoolingResource.is_active == True
        ).all()
        for resource in resources:
            resources_by_comm.setdefault(resource.community_code, []).append(resource)

    snapshots = []
    for comm in communities:
        statuses, snapshot = activity[comm.name]
        risk_statuses = [
            status for status in statuses
            if status.risk_level in HEAT_RISK_LABELS.values()
        ]
        risk_counts, confirmed_counts = _build_risk_counts(risk_statuses)
        confirmed_total = sum(1 for status in statuses if status.confirmed_at)
        help_count = sum(1 for s in statuses if s.help_flag)
        escalation_count = sum(
            1 for s in statuses if relay_stage_rank(s.relay_stage) >= relay_stage_rank(AUTO_ESCALATE_STAGE)
        )
        total_people = snapshot.get('total_people', 0)
        help_rate = (help_count / total_people) if total_people else 0

        location = normalize_location_name(comm.name)
        weather_data, _heat_result, risk_label = load_heat_risk(location)
        window = _community_window(weather_data, risk_label)
        weather_available = window is not None
        if not weather_available:
            risk_label = WEATHER_WAITING_LABEL
        resources = resources_by_comm.get(comm.name, [])
        outreach_suggestions = _build_outreach_suggestions(
            snapshot.get('total_people', 0),
            snapshot['rate_counts']['confirmation'],
            help_count,
            escalation_count,
            snapshot.get('risk_distribution', {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0})
        )
        snapshots.append({
            'community': comm,
            **snapshot,
            'risk_counts': risk_counts,
            'confirmed_counts': confirmed_counts,
            'confirmed_total': confirmed_total,
            'help_count': help_count,
            'escalation_count': escalation_count,
            # 工作台沿用登记社区求助数，详情页则取当前成员的求助数。
            'rate_counts': {**snapshot['rate_counts'], 'help': help_count},
            'help_rate': round(help_rate, 4),
            'flag_count': escalation_count,
            'risk_label': risk_label,
            'weather_available': weather_available,
            'share_window': window,
            'outreach_suggestions': outreach_suggestions,
            'group_message': (
                _build_community_message(
                    comm.name, risk_label, resources, window=window,
                )
                if weather_available else None
            )
        })

    return render_template(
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
    is_admin = getattr(current_user, 'role', None) == 'admin'
    snapshot = community_snapshot(community_code, status_date)
    statuses = DailyStatus.query.join(
        Pair,
        Pair.id == DailyStatus.pair_id,
    ).filter(
        DailyStatus.community_code == community_code,
        DailyStatus.status_date == status_date,
        Pair.status == 'active',
    ).order_by(DailyStatus.updated_at.desc()).all()
    pair_map = {}
    if is_admin:
        pair_ids = {status.pair_id for status in statuses}
        pairs = Pair.query.filter(Pair.id.in_(pair_ids)).all() if pair_ids else []
        pair_map = {pair.id: pair for pair in pairs}

    risk_statuses = [
        status for status in statuses
        if status.risk_level in HEAT_RISK_LABELS.values()
    ]
    risk_counts, confirmed_counts = _build_risk_counts(risk_statuses)
    confirmed_total = sum(1 for status in statuses if status.confirmed_at)
    help_count = sum(1 for s in statuses if s.help_flag)
    escalation_count = sum(
        1 for s in statuses if relay_stage_rank(s.relay_stage) >= relay_stage_rank(AUTO_ESCALATE_STAGE)
    )

    location = normalize_location_name(community_code)
    weather_data, _heat_result, risk_label = load_heat_risk(location)
    window = _community_window(weather_data, risk_label)
    weather_available = window is not None
    if not weather_available:
        risk_label = WEATHER_WAITING_LABEL

    debrief_total = Debrief.query.filter_by(
        community_code=community_code,
        date=status_date
    ).count()
    debrief_optin = Debrief.query.filter(
        Debrief.community_code == community_code,
        Debrief.date == status_date,
        Debrief.pair_id.isnot(None)
    ).count()
    resources = CoolingResource.query.filter_by(
        community_code=community_code,
        is_active=True
    ).all()
    outreach_suggestions = _build_outreach_suggestions(
        snapshot.get('total_people', 0),
        snapshot['rate_counts']['confirmation'],
        help_count,
        escalation_count,
        snapshot.get('risk_distribution', {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0})
    )

    return render_template(
        'community_detail.html',
        community=community,
        snapshot=snapshot,
        statuses=statuses,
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
        share_window=window,
        outreach_suggestions=outreach_suggestions,
        group_message=(
            _build_community_message(
                community_code, risk_label, resources, window=window,
            )
            if weather_available else None
        ),
        status_date=status_date
    )


def community_wechat(community_code):
    """社区微信提醒"""
    if not _require_roles('community', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    community_code = _normalize_code(community_code)
    if not community_code or not _community_access_allowed(community_code):
        flash('无权访问该社区', 'error')
        return redirect(url_for('user.community_dashboard'))

    location = normalize_location_name(community_code)
    weather_data, _heat_result, risk_label = load_heat_risk(location)
    window = _community_window(weather_data, risk_label)
    weather_available = window is not None

    message = ''
    if weather_available:
        # 固定原社区索引按主键返回的次序，避免新增索引改变微信里展示的前三处。
        resources = (
            CoolingResource.query.filter_by(community_code=community_code, is_active=True)
            .with_entities(CoolingResource.name, CoolingResource.address_hint)
            .order_by(CoolingResource.id.asc())
            .limit(3).all()
        )
        message = _build_community_message(
            community_code, risk_label, resources, window=window, include_entry=False,
        )

    return render_template(
        'community_wechat.html',
        message=message,
        community_code=community_code,
        weather_available=weather_available,
        share_window=window,
    )


def community_announce():
    """生成宣传材料"""
    if not _require_roles('community', 'caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    community_code = sanitize_input(request.args.get('community'), max_length=100)
    if current_user.role == 'community':
        authorized = getattr(current_user, 'authorized_community', None)
        if not authorized or (community_code and not _community_access_allowed(community_code)):
            flash('无权访问该社区，请联系管理员分配管辖社区', 'error')
            return redirect(url_for('user.community_dashboard'))
        community_code = authorized
    if not community_code:
        community_code = getattr(current_user, 'community', None)
    location = normalize_location_name(community_code)
    display_location = community_code or location
    weather_data, _heat_result, risk_label = load_heat_risk(location)
    window = _community_window(weather_data, risk_label)
    weather_available = window is not None
    actions = action_plan(risk_label) if weather_available else []
    updated_at = now_local()

    source_lines = list(ANNOUNCE_SOURCE_LINES)
    messages = {}
    if weather_available:
        source_lines.insert(0, f"天气：{window['source']}。")
        messages = {
            'elder': _build_announce_message(
                '高温提醒｜老人版',
                display_location,
                risk_label,
                actions,
                extra_lines=['如有不适请及时联系家人或社区。'],
                updated_at=updated_at,
                source_lines=source_lines,
                window=window,
            ),
            'caregiver': _build_announce_message(
                '高温提醒｜家属版',
                display_location,
                risk_label,
                actions,
                extra_lines=['问问老人今天有什么安排，需不需要帮忙。'],
                updated_at=updated_at,
                source_lines=source_lines,
                window=window,
            ),
            'community': _build_announce_message(
                '高温提醒｜社区版',
                display_location,
                risk_label,
                actions,
                extra_lines=['请先核对今天的求助记录，再联系风险较高或还没确认的家庭。'],
                updated_at=updated_at,
                source_lines=source_lines,
                window=window,
            )
        }

    return render_template(
        'community_announce.html',
        messages=messages,
        location=display_location,
        risk_label=risk_label if weather_available else WEATHER_WAITING_LABEL,
        weather_available=weather_available,
        share_window=window,
        updated_at=updated_at,
        disclaimer_lines=ANNOUNCE_DISCLAIMER_LINES,
        source_lines=source_lines
    )


def _map_coordinates(point):
    """整对校验，显式配置有误时保留缺测，避免混用坐标来源。"""
    if not isinstance(point, (tuple, list)) or len(point) != 2:
        return None
    lon, lat = map(parse_finite_number, point)
    if lon is None or lat is None or not (-180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    return [lon, lat]


def community_risk():
    """社区风险地图"""
    from core.community_access import patient_community_scope
    community_scope = patient_community_scope()
    if community_scope == ():
        return render_template('community_access_denied.html'), 403
    coords_map = current_app.config.get('COMMUNITY_COORDS_GCJ') or {}
    communities_query = Community.query.with_entities(Community.name, Community.longitude, Community.latitude)
    disease_query = MedicalRecord.query.with_entities(MedicalRecord.disease_category)
    if community_scope is not None:
        communities_query = communities_query.filter(Community.name.in_(community_scope))
        disease_query = disease_query.filter(MedicalRecord.community.in_(community_scope))
    # 以获准的档案为清单。配置优先，档案缺一轴时由后续已授权的排名提供整对坐标。
    coordinates = {}
    for name, longitude, latitude in communities_query:
        if name in coords_map:
            coordinates[name] = _map_coordinates(coords_map[name])
        elif longitude is not None and latitude is not None:
            coordinates[name] = _map_coordinates((longitude, latitude))
    disease_options = [
        row[0] for row in (
            disease_query
            .filter(MedicalRecord.disease_category.isnot(None))
            .distinct()
            .order_by(MedicalRecord.disease_category)
            .all()
        ) if row[0]
    ]

    return render_template('community_risk.html',
                           community_risk_levels=community_level_legend(),
                           community_risk_level_note=COMMUNITY_LEVEL_NOTE,
                           community_coords=coordinates,
                           disease_options=disease_options,
                           default_analysis_date=today_local().isoformat(),
                           default_window_days=30)

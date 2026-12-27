# -*- coding: utf-8 -*-
"""Community-related routes."""
import logging
import math

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user

from core.db_models import Community, CommunityDaily, CoolingResource, DailyStatus, Debrief, MedicalRecord, Pair
from core.time_utils import now_local, today_local
from core.weather import (
    get_consecutive_hot_days,
    get_weather_with_cache,
    is_heat_action_weather_ready,
    normalize_location_name,
    weather_source_label,
)
from services.family_reminders import sharing_window
from services.heat_action_service import HeatActionService
from utils.validators import sanitize_input

from ._common import (
    ANNOUNCE_DISCLAIMER_LINES,
    ANNOUNCE_SOURCE_LINES,
    HEAT_RISK_LABELS,
    _action_plan,
    _normalize_code,
    _require_roles
)
from ._helpers import (
    _build_announce_message,
    _build_community_message,
    _build_community_snapshot,
    _build_outreach_suggestions,
    _community_access_allowed,
    _user_acl_community,
)

logger = logging.getLogger(__name__)

_REQUIRED_HEAT_WEATHER_FIELDS = (
    'temperature',
    'temperature_max',
    'temperature_min',
    'humidity',
)
_WEATHER_WAITING_LABEL = '天气更新中'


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


def _load_heat_risk(location):
    """读取真实天气并计算热风险；失败时不输出风险结论。"""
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
    risk = heat_result.get('risk_level') if isinstance(heat_result, dict) else None
    risk_label = HEAT_RISK_LABELS.get(risk) if isinstance(risk, str) else None
    return weather_data, heat_result, risk_label


def _community_window(weather_data, risk_label):
    """只转发本次核实过来源、观测时间与等级的天气。"""
    if risk_label not in HEAT_RISK_LABELS.values() or not isinstance(weather_data, dict):
        return None
    source = weather_source_label(weather_data)
    labels = {'QWeather': 'QWeather', 'Open-Meteo': 'Open-Meteo 模型估算'}
    if source not in labels:
        return None
    window = sharing_window(weather_data)
    return {**window, 'source': labels[source]} if window else None


def community_dashboard():
    """社区工作台"""
    if not _require_roles('community', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    status_date = today_local()
    if getattr(current_user, 'role', None) == 'admin':
        communities = Community.query.order_by(Community.name).all()
    else:
        community_code = _user_acl_community()
        if not community_code:
            flash('尚未分配运营社区，请联系管理员', 'error')
            return redirect(url_for('user.user_dashboard'))
        communities = Community.query.filter_by(name=community_code).all()

    community_codes = [comm.name for comm in communities]
    statuses_by_comm = {code: [] for code in community_codes}
    community_daily_by_comm = {code: None for code in community_codes}
    resources_by_comm = {code: [] for code in community_codes}
    if community_codes:
        statuses = DailyStatus.query.join(
            Pair,
            Pair.id == DailyStatus.pair_id,
        ).filter(
            DailyStatus.community_code.in_(community_codes),
            DailyStatus.status_date == status_date,
            Pair.status == 'active',
        ).all()
        for status in statuses:
            statuses_by_comm.setdefault(status.community_code, []).append(status)

        community_dailies = CommunityDaily.query.filter(
            CommunityDaily.community_code.in_(community_codes),
            CommunityDaily.date == status_date
        ).all()
        for record in community_dailies:
            community_daily_by_comm[record.community_code] = record

        resources = CoolingResource.query.filter(
            CoolingResource.community_code.in_(community_codes),
            CoolingResource.is_active == True
        ).all()
        for resource in resources:
            resources_by_comm.setdefault(resource.community_code, []).append(resource)

    snapshots = []
    for comm in communities:
        statuses = statuses_by_comm.get(comm.name, [])
        snapshot = _build_community_snapshot(
            comm.name,
            status_date,
            record=community_daily_by_comm.get(comm.name),
            statuses=statuses
        )
        risk_counts = snapshot['risk_distribution']
        confirmed_counts = snapshot['confirmed_risk_distribution']
        confirmed_total = snapshot['confirmed_count']
        help_count = snapshot['help_count']
        escalation_count = snapshot['escalation_count']

        location = normalize_location_name(comm.name)
        weather_data, _heat_result, risk_label = _load_heat_risk(location)
        window = _community_window(weather_data, risk_label)
        weather_available = window is not None
        if not weather_available:
            risk_label = _WEATHER_WAITING_LABEL
        resources = resources_by_comm.get(comm.name, [])
        outreach_suggestions = _build_outreach_suggestions(
            snapshot.get('total_people', 0),
            confirmed_total,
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
            'help_rate': snapshot['help_rate'],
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
    snapshot = _build_community_snapshot(community_code, status_date)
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

    risk_counts = snapshot['risk_distribution']
    confirmed_counts = snapshot['confirmed_risk_distribution']
    confirmed_total = snapshot['confirmed_count']
    help_count = snapshot['help_count']
    escalation_count = snapshot['escalation_count']

    location = normalize_location_name(community_code)
    weather_data, _heat_result, risk_label = _load_heat_risk(location)
    window = _community_window(weather_data, risk_label)
    weather_available = window is not None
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
    resources = CoolingResource.query.filter_by(
        community_code=community_code,
        is_active=True
    ).all()
    outreach_suggestions = _build_outreach_suggestions(
        snapshot.get('total_people', 0),
        confirmed_total,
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
    weather_data, _heat_result, risk_label = _load_heat_risk(location)
    window = _community_window(weather_data, risk_label)
    weather_available = window is not None
    actions = _action_plan(risk_label) if weather_available else []
    resources = CoolingResource.query.filter_by(
        community_code=community_code,
        is_active=True
    ).all()

    message = ''
    if weather_available:
        message = _build_community_message(
            community_code, risk_label, resources, window=window, include_entry=False,
        )

    return render_template(
        'community_wechat.html',
        message=message,
        community_code=community_code,
        risk_label=risk_label if weather_available else _WEATHER_WAITING_LABEL,
        weather_available=weather_available,
        share_window=window,
        actions=actions,
        resources=resources
    )


def community_announce():
    """生成宣传材料"""
    if not _require_roles('community', 'caregiver', 'admin'):
        return redirect(url_for('user.user_dashboard'))

    requested_community = sanitize_input(
        request.args.get('community'),
        max_length=100,
    )
    if getattr(current_user, 'role', None) == 'admin':
        community_code = _normalize_code(requested_community)
    else:
        authorized_community = _user_acl_community()
        community_code = _normalize_code(
            requested_community or authorized_community,
        )
        if not community_code or not _community_access_allowed(community_code):
            flash('你没有权限为这个社区生成宣传材料。', 'error')
            return redirect(url_for('user.user_dashboard'))
    location = normalize_location_name(community_code)
    display_location = community_code or location
    weather_data, _heat_result, risk_label = _load_heat_risk(location)
    window = _community_window(weather_data, risk_label)
    weather_available = window is not None
    actions = _action_plan(risk_label) if weather_available else []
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
        risk_label=risk_label if weather_available else _WEATHER_WAITING_LABEL,
        weather_available=weather_available,
        share_window=window,
        updated_at=updated_at,
        disclaimer_lines=ANNOUNCE_DISCLAIMER_LINES,
        source_lines=source_lines
    )


def community_risk():
    """社区风险地图"""
    from core.community_access import patient_community_scope
    community_scope = patient_community_scope()
    if community_scope == ():
        return render_template('community_access_denied.html'), 403
    coords_map = current_app.config.get('COMMUNITY_COORDS_GCJ', {})
    communities_query = Community.query
    disease_query = MedicalRecord.query.with_entities(MedicalRecord.disease_category)
    if community_scope is not None:
        communities_query = communities_query.filter(Community.name.in_(community_scope))
        disease_query = disease_query.filter(MedicalRecord.community.in_(community_scope))
    communities = communities_query.all()
    disease_options = [
        row[0] for row in (
            disease_query
            .filter(MedicalRecord.disease_category.isnot(None))
            .distinct()
            .order_by(MedicalRecord.disease_category)
            .all()
        ) if row[0]
    ]

    # 转换为字典列表，避免JSON序列化错误
    communities_data = []
    for comm in communities:
        coords = coords_map.get(comm.name)
        if coords and len(coords) == 2:
            longitude, latitude = coords[0], coords[1]
        else:
            longitude, latitude = comm.longitude, comm.latitude
        communities_data.append({
            'id': comm.id,
            'name': comm.name,
            'location': comm.location,
            'latitude': latitude,
            'longitude': longitude,
            'population': comm.population,
            'elderly_ratio': comm.elderly_ratio,
            'chronic_disease_ratio': comm.chronic_disease_ratio,
            'vulnerability_index': comm.vulnerability_index,
            'risk_level': comm.risk_level
        })
    return render_template('community_risk.html',
                           communities=communities_data,
                           community_coords=coords_map,
                           disease_options=disease_options,
                           default_analysis_date=today_local().isoformat(),
                           default_window_days=30)

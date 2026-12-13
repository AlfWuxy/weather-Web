# -*- coding: utf-8 -*-
"""User-facing helper utilities."""
import json
from datetime import timedelta

from flask import current_app, has_app_context, url_for
from flask_login import current_user

from core.extensions import db
from core.heat_inputs import heat_notice, outdoor_notices
from core.notifications import create_notification
from core.security import hash_short_code
from core.time_utils import now_local, today_local, utcnow, ensure_utc_aware
from core.weather import is_demo_mode
from core.db_models import CommunityDaily, DailyStatus, Notification, Pair, User
from services.action_events import (
    active_analysis_pair_ids, fill_community_daily_action_columns,
    help_notification_hash, help_status_index, is_open_help, pair_hash,
)
from utils.parsers import safe_json_loads

from ._common import (
    ANNOUNCE_DISCLAIMER_LINES,
    ANNOUNCE_SOURCE_LINES,
    AUTO_ESCALATE_AFTER,
    AUTO_ESCALATE_STAGE,
    RELAY_STAGE_LABELS,
    _action_plan,
    _generate_elder_code,
    _generate_short_code,
    _normalize_code,
    _relay_stage_rank,
    _risk_level_value
)

_MISSING = object()


def _notify_community_escalation(statuses, status_date):
    """求助或行动链升级至 backup/community 时向对应社区账号写入去重站内 Notification。"""
    if not statuses or not (has_app_context() and current_app.config.get('FEATURE_NOTIFICATIONS')):
        return 0
    backup_rank = _relay_stage_rank('backup')
    by_community = {}
    candidates = [s for s in statuses if s and _relay_stage_rank(s.relay_stage) >= backup_rank]
    if not candidates:
        return 0
    help_index = help_status_index(candidates)
    for status in candidates:
        if status.help_flag:
            if not is_open_help(status, help_index):
                continue
        elif status.closed_at:
            continue
        comm = getattr(status, 'community_code', None)
        if not comm:
            continue
        by_community.setdefault(comm, []).append(status)
    if not by_community:
        return 0

    sent_count = 0
    for comm_code, comm_statuses in by_community.items():
        eligible = active_analysis_pair_ids(community_codes=[comm_code])
        comm_statuses = [s for s in comm_statuses if s.pair_id in eligible]
        if not comm_statuses:
            continue
        community_users = User.query.filter(
            User.role == 'community',
            User.authorized_community == comm_code,
        ).all()
        if not community_users:
            continue
        action_url = f'/community/{comm_code}'
        try:
            action_url = url_for('user.community_detail', community_code=comm_code)
        except Exception:
            pass
        for cu in community_users:
            existing = Notification.query.filter_by(
                user_id=cu.id,
                category='community_escalation',
            ).all()
            seen_keys = set()
            old_help = set()
            for item in existing:
                meta = safe_json_loads(getattr(item, 'meta', None), {})
                if isinstance(meta, dict):
                    key = (meta.get('pair_hash'), meta.get('relay_stage'), meta.get('status_date'))
                    seen_keys.add((*key, meta.get('round_hash')))
                    if meta.get('help_flag') is True and 'round_hash' not in meta:
                        old_help.add(key)
            for status in comm_statuses:
                p_hash = pair_hash(status.pair_id)
                stage = getattr(status, 'relay_stage', None) or 'backup'
                date_str = (getattr(status, 'status_date', None) or status_date).isoformat()
                round_hash = help_notification_hash(status, help_index)
                dedupe_key = (p_hash, stage, date_str, round_hash)
                if dedupe_key in seen_keys:
                    continue
                # 旧版站内提醒没有轮次标记。首轮沿用原去重记录，二次求助独立判断。
                day = help_index.get((status.pair_id, status.status_date))
                if day and day.attempts == 1 and dedupe_key[:3] in old_help:
                    continue
                stage_label = RELAY_STAGE_LABELS.get(stage, stage)
                is_help = bool(getattr(status, 'help_flag', False))
                title = '社区求助升级提醒' if is_help else '行动升级跟进提醒'
                message = (
                    f'{comm_code} 有配对（编号 {p_hash}）'
                    f'{"发起求助并" if is_help else ""}升级至「{stage_label}」，请及时查看处理。'
                )
                created = create_notification(
                    cu.id,
                    title=title,
                    message=message,
                    level=('danger' if (is_help or stage == 'emergency') else 'warning'),
                    category='community_escalation',
                    member_id=None,
                    action_url=action_url,
                    meta={
                        'type': 'community_escalation',
                        'community_code': comm_code,
                        'pair_hash': p_hash,
                        'relay_stage': stage,
                        'status_date': date_str,
                        'help_flag': is_help,
                        'round_hash': round_hash,
                    },
                )
                if created is not None:
                    seen_keys.add(dedupe_key)
                    sent_count += 1
    return sent_count


def _auto_escalate_overdue_statuses(statuses, status_date, target_stage=AUTO_ESCALATE_STAGE):
    if not statuses:
        return 0
    now = utcnow()
    target_rank = _relay_stage_rank(target_stage)
    updated_communities = set()
    escalated_statuses = []
    updated_count = 0
    help_index = help_status_index(statuses)
    for status in statuses:
        if status.help_flag:
            if not is_open_help(status, help_index):
                continue
            # 报平安与求助是不同动作。求助超时从本轮发起开始计，不能从当天打开页面开始。
            day = help_index.get((status.pair_id, status.status_date))
            created_at = day.request.created_at if day and day.request else status.created_at
        else:
            if status.closed_at or status.confirmed_at:
                continue
            created_at = status.created_at
        if not created_at or now - ensure_utc_aware(created_at) <= AUTO_ESCALATE_AFTER:
            continue
        if _relay_stage_rank(status.relay_stage) >= target_rank:
            continue
        status.relay_stage = target_stage
        updated_communities.add(status.community_code)
        escalated_statuses.append(status)
        updated_count += 1
    if updated_communities:
        db.session.commit()
        for code in updated_communities:
            _refresh_community_daily(code, status_date)
        _notify_community_escalation(escalated_statuses, status_date)
    return updated_count

def _build_recent_series(pair_id, days=7):
    end_date = today_local()
    start_date = end_date - timedelta(days=days - 1)
    statuses = DailyStatus.query.filter(
        DailyStatus.pair_id == pair_id,
        DailyStatus.status_date >= start_date,
        DailyStatus.status_date <= end_date
    ).all()
    status_map = {item.status_date: item for item in statuses}
    series = []
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        status = status_map.get(day)
        risk_label = status.risk_level if status else None
        series.append({
            'date': day.strftime('%m-%d'),
            'risk_label': risk_label,
            'risk_value': _risk_level_value(risk_label),
            'confirmed': 1 if status and status.confirmed_at else 0
        })
    return series


def _build_risk_counts(statuses):
    counts = {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0}
    confirmed = {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0}
    for status in statuses:
        label = status.risk_level or '低风险'
        if label not in counts:
            continue
        counts[label] += 1
        if status.confirmed_at:
            confirmed[label] += 1
    return counts, confirmed


def _build_outreach_suggestions(total_people, confirmed_count, help_count, escalation_count, risk_distribution):
    suggestions = []
    extreme_count = risk_distribution.get('极高', 0)
    high_count = risk_distribution.get('高风险', 0) + extreme_count
    if total_people <= 0:
        suggestions.append('优先完成短码绑定，建立行动名单。')
        return suggestions
    if help_count > 0:
        suggestions.append('还有求助尚未结案，请优先处理并回访。')
    pending = max(total_people - confirmed_count, 0)
    if pending > 0:
        suggestions.append(f'仍有{pending}户未确认，优先联系高风险家庭。')
    if extreme_count > 0:
        suggestions.append(f'极高风险{extreme_count}户，建议当天优先确认。')
    if high_count > 0:
        suggestions.append(f'高风险{high_count}户，建议当天上门或电话提醒。')
    if escalation_count > 0:
        suggestions.append('升级链已触发，安排社区人员跟进并记录进展。')
    if not suggestions:
        suggestions.append('确认率良好，继续关注天气变化与行动完成度。')
    return suggestions[:3]


def _build_caregiver_message(pair, alert_kind=None, weather_data=None, member=None, action_link=None, heat_result=None):
    """家属转发草稿。只引用已核验天气，不转发健康档案原文或姓名。"""
    if not action_link:
        action_link = url_for('public.elder_entry', short_code=pair.short_code, _external=True)
    relation = (getattr(member, 'relation', None) or '').strip() if member else ''
    address = ('妈' if relation in ('母亲', '妈妈', '妈') else
               '爸' if relation in ('父亲', '爸爸', '爸') else '您')
    result = heat_result if isinstance(heat_result, dict) else {}
    # 消息中的高低温提示分别取证，旧的 alert_kind 不足以证明当前达线。
    hot = heat_notice(weather_data)
    outdoor = outdoor_notices(weather_data)
    active = result.get('active_hazards') or []
    lines = ['【天气行动提醒】', f'{address}，出门前我们一起看看往返天气，约好联系时间。']
    if hot:
        lines.append(hot)
    lines.extend(outdoor.values())
    if 'air' in active:
        lines.append('请先查看当地空气质量提示，考虑调整户外活动和开窗时间。')
    if hot or 'heat' in active:
        lines.append('准备好凉爽的休息环境。先核对室温，不要只靠风扇降温。饮水有医嘱时按医嘱安排。')
    if not hot and not outdoor and not active:
        lines.append('出发前再查当地最新预警，临时需要接送就告诉我。')
    lines.append('如有明显不适，请及时寻求帮助。')
    lines.append(f'（可选）行动页：{action_link}  短码：{pair.short_code}')
    return '\n'.join(lines)


def _build_community_message(community_code, risk_label, resources, *, heat_result=None):
    action_link = url_for('public.action_check', _external=True)
    lines = [
        '【社区天气行动提醒】',
        f'社区：{community_code}',
        f'今日天气行动参考：{risk_label}',
        '行动建议（非医疗诊断/治疗）：'
    ]
    for item in _action_plan(risk_label, heat_result=heat_result):
        lines.append(f'- {item["title"]}：{item["detail"]}')
    if resources and 'heat' in ((heat_result or {}).get('active_hazards') or []):
        lines.append('避暑点候选，出发前请先核实是否开放。')
        for item in resources[:3]:
            name_line = f'- {item.name}'
            if item.address_hint:
                name_line += f'（{item.address_hint}）'
            lines.append(name_line)
    lines.append(f'行动入口：{action_link}')
    lines.append('如需帮助请联系社区服务人员。')
    return '\n'.join(lines)


def _build_announce_message(title, location, risk_label, actions, extra_lines=None, updated_at=None):
    if updated_at is None:
        updated_at = now_local()
    lines = [
        f'【{title}】',
        f'地点：{location}',
        f'今日天气行动参考：{risk_label}'
    ]
    if extra_lines:
        lines.extend(extra_lines)
    if actions:
        lines.append('行动建议：')
        for item in actions[:3]:
            lines.append(f'- {item["title"]}：{item["detail"]}')
    lines.append('免责声明：')
    lines.extend([f'- {item}' for item in ANNOUNCE_DISCLAIMER_LINES])
    lines.append('数据来源：')
    lines.extend([f'- {item}' for item in ANNOUNCE_SOURCE_LINES])
    lines.append(f'更新时间：{updated_at.strftime("%Y-%m-%d %H:%M")}')
    return '\n'.join(lines)


def _ensure_demo_statuses(community_code, status_date, caregiver_id=None, pair_count=3):
    if not is_demo_mode():
        return
    if not community_code:
        return
    existing = DailyStatus.query.filter_by(
        community_code=community_code,
        status_date=status_date
    ).count()
    if existing:
        return

    pairs = Pair.query.filter_by(
        community_code=community_code,
        status='active'
    ).limit(pair_count).all()
    if not pairs:
        if caregiver_id is None:
            caregiver_id = current_user.id
        for _ in range(pair_count):
            short_code = _generate_short_code()
            pair = Pair(
                caregiver_id=caregiver_id,
                community_code=community_code,
                elder_code=_generate_elder_code(),
                short_code=short_code,
                short_code_hash=hash_short_code(short_code),
                status='active',
                last_active_at=utcnow()
            )
            db.session.add(pair)
            pairs.append(pair)
        db.session.flush()

    now = utcnow()
    risk_labels = ['低风险', '中风险', '高风险', '极高']
    for idx, pair in enumerate(pairs):
        status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
        if status:
            continue
        label = risk_labels[min(idx, len(risk_labels) - 1)]
        status = DailyStatus(
            pair_id=pair.id,
            status_date=status_date,
            community_code=pair.community_code,
            risk_level=label,
            confirmed_at=now - timedelta(hours=idx + 1) if idx % 2 == 0 else None,
            help_flag=idx == 2,
            relay_stage='caregiver' if idx == 2 else 'none'
        )
        db.session.add(status)
    db.session.commit()
    _refresh_community_daily(community_code, status_date)


def _user_acl_community(user=None):
    """运营 ACL 社区只认 authorized_community，缺失时关闭访问。

    - authorized_community：仅 admin 可写，社区角色管辖边界
    - community：定位/展示，可自改，绝不参与横向 ACL
    """
    subject = user if user is not None else current_user
    return _normalize_code(getattr(subject, 'authorized_community', None))


def _community_access_allowed(community_code):
    if getattr(current_user, 'role', None) == 'admin':
        return True
    user_code = _user_acl_community(current_user)
    target = _normalize_code(community_code)
    return bool(user_code) and bool(target) and user_code == target


def _open_help_statuses(community_codes, pair_ids, through):
    """先限定现有社区权限，再核对每个业务日的最后一轮求助。

    早期版本可能沿用了上轮 closed_at。用事件核对疑似旧结案，
    无事件的存量状态仅供人工核对，不补造行动事件。
    """
    if not pair_ids or not community_codes:
        return []
    candidates = DailyStatus.query.join(Pair, Pair.id == DailyStatus.pair_id).filter(
        DailyStatus.pair_id.in_(pair_ids),
        DailyStatus.community_code == Pair.community_code,
        DailyStatus.community_code.in_(community_codes),
        DailyStatus.help_flag.is_(True),
        DailyStatus.status_date <= through,
    )
    # 旧版还可能在第二次求助后凭上轮确认关单。只看 closed_at 与求助时间的先后仍会漏掉。
    # 扫描时只取业务日和标志，核实为未结案后才读取相应状态对象。
    rows = candidates.with_entities(
        DailyStatus.id, DailyStatus.pair_id, DailyStatus.status_date,
        DailyStatus.help_flag, DailyStatus.closed_at,
    ).all()
    index = help_status_index(rows)
    keep = [row.id for row in rows if is_open_help(row, index)]
    if not keep:
        return []
    return candidates.filter(DailyStatus.id.in_(keep)).order_by(
        DailyStatus.status_date.desc(), DailyStatus.updated_at.desc()
    ).all()


def _daily_inputs(community_code, status_date, statuses):
    pair_ids = active_analysis_pair_ids(community_codes=[community_code])
    if statuses is _MISSING:
        statuses = DailyStatus.query.filter(
            DailyStatus.community_code == community_code,
            DailyStatus.status_date == status_date,
            DailyStatus.pair_id.in_(pair_ids),
        ).all() if pair_ids else []
    else:
        statuses = [
            s for s in statuses if s.pair_id in pair_ids and s.community_code == community_code
            and s.status_date == status_date
        ]
    return pair_ids, statuses


def _daily_summary(total, confirmed, escalated, open_help):
    if total <= 0:
        return '暂无可用行动数据。'
    if open_help:
        return f'还有{open_help}次求助尚未结案，请尽快联系。'
    if escalated:
        return f'已有{escalated}个家庭进入升级链，优先安排社区跟进。'
    if total > confirmed:
        return f'仍有{total - confirmed}个家庭未确认，建议分批提醒。'
    return '全部家庭已完成确认，继续关注高温变化与行动完成度。'


def _daily_totals(pair_ids, status_date, statuses, record):
    """入库和展示采用相同分母。日报缓存不能证明今天的求助是否已响应。"""
    help_index = help_status_index(statuses)
    fill_community_daily_action_columns(record, pair_ids, status_date, statuses, help_index=help_index)
    total = len(pair_ids)
    confirmed = sum(1 for status in statuses if status.confirmed_at)
    escalated = sum(
        1 for status in statuses
        if _relay_stage_rank(status.relay_stage) >= _relay_stage_rank(AUTO_ESCALATE_STAGE)
        and (is_open_help(status, help_index) if status.help_flag else not status.closed_at)
    )
    risk_dist = {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0}
    for status in statuses:
        if status.risk_level in risk_dist:
            risk_dist[status.risk_level] += 1
    record.total_people = total
    record.escalation_rate = round(escalated / total, 4) if total else 0
    record.risk_distribution = json.dumps(risk_dist, ensure_ascii=False)
    record.outreach_summary = _daily_summary(total, confirmed, escalated, record.open_help_count)
    return risk_dist, escalated, confirmed


def _build_community_snapshot(community_code, status_date, record=_MISSING, statuses=_MISSING,
                              *, overnight_helps=_MISSING):
    # 兼容传入旧 record 的调用者，统计始终按当前关系、状态与事件即时重算。读取时不回写日报。
    pair_ids, statuses = _daily_inputs(community_code, status_date, statuses)
    if overnight_helps is _MISSING:
        overnight_helps = _open_help_statuses([community_code], pair_ids, status_date - timedelta(days=1))
    overnight_count = sum(
        1 for s in overnight_helps if s.pair_id in pair_ids and s.community_code == community_code
        and s.status_date < status_date
    )
    record = CommunityDaily(community_code=community_code, date=status_date)
    risk_dist, escalated, confirmed = _daily_totals(pair_ids, status_date, statuses, record)
    total = record.total_people
    open_total = record.open_help_count + overnight_count
    # 求助率按当天曾发出求助的户数计。未结案数按业务日与照护关系去重，另列跨夜数。
    requested = sum(1 for s in statuses if s.help_flag)
    return {
        'total_people': total,
        'confirm_rate': record.confirm_rate,
        'self_report_rate': record.self_report_rate,
        'understood_rate': record.understood_rate,
        'verified_rate': record.verified_rate,
        'open_help_count': open_total,
        'overnight_help_count': overnight_count,
        'unknown_count': record.unknown_count,
        'escalation_rate': record.escalation_rate,
        'risk_distribution': risk_dist,
        'outreach_summary': _daily_summary(total, confirmed, escalated, open_total),
        'help_rate': round(requested / total, 4) if total else 0,
        'flag_count': escalated,
    }


def _refresh_community_daily(community_code, status_date, *, notify=True):
    pair_ids, statuses = _daily_inputs(community_code, status_date, _MISSING)
    record = CommunityDaily.query.filter_by(community_code=community_code, date=status_date).first()
    if not record:
        record = CommunityDaily(community_code=community_code, date=status_date)
        db.session.add(record)
    _daily_totals(pair_ids, status_date, statuses, record)
    db.session.commit()
    if notify:
        _notify_community_escalation(statuses, status_date)

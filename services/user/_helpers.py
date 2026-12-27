# -*- coding: utf-8 -*-
"""User-facing helper utilities."""
import json
from datetime import timedelta

from flask import current_app, has_app_context, url_for
from flask_login import current_user
from sqlalchemy.exc import IntegrityError

from core.extensions import db
from core.heat_inputs import LOCAL, heat_notice, outdoor_notices
from core.notifications import create_notification
from core.security import hash_short_code
from core.time_utils import now_local, today_local, utcnow, ensure_utc_aware
from core.weather import is_demo_mode
from core.db_models import CommunityDaily, DailyStatus, FamilyMember, Notification, Pair, User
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


def _active_care_pairs():
    """列表、详情和升级共同要求照护关系有效，关联档案仍归本家庭。"""
    owned_member = db.session.query(FamilyMember.id).filter(
        FamilyMember.id == Pair.member_id, FamilyMember.user_id == Pair.caregiver_id,
    ).exists()
    return Pair.query.filter(Pair.status == 'active', Pair.member_id.is_(None) | owned_member)


def _community_pair_ids(community_codes):
    ids = active_analysis_pair_ids(community_codes=community_codes)
    return {row.id for row in _active_care_pairs().filter(Pair.id.in_(ids)).with_entities(Pair.id)} if ids else set()


def _relay_key(status):
    return status.id, status.pair_id, status.community_code, status.status_date


def _begin_relay_write():
    """SQLite 不支持行锁，先取得写入权再读取要更新的状态。"""
    connection = db.session.connection()
    if connection.dialect.name == 'sqlite' and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('BEGIN IMMEDIATE')


def _locked_relay_statuses(keys, *, caregiver_id=None):
    """与求助、回执共用照护关系锁。排队后重查归属和日报，不能沿用页面查询的旧对象。"""
    _begin_relay_write()
    pairs = _active_care_pairs().filter(Pair.id.in_({key[1] for key in keys}))
    if caregiver_id is not None:
        pairs = pairs.filter(Pair.caregiver_id == caregiver_id)
    owners = {row.id: row.community_code for row in pairs.with_entities(
        Pair.id, Pair.community_code,
    ).order_by(Pair.id).with_for_update()}
    eligible = set(owners) & active_analysis_pair_ids(community_codes=set(owners.values()))
    statuses = DailyStatus.query.filter(
        DailyStatus.id.in_({key[0] for key in keys}), DailyStatus.pair_id.in_(eligible),
    ).order_by(DailyStatus.id).populate_existing().with_for_update()
    return [s for s in statuses if _relay_key(s) in keys and s.community_code
            and owners.get(s.pair_id) == s.community_code]


def _community_notification_keys(user_id):
    seen, legacy = set(), set()
    rows = db.session.query(Notification.meta).filter_by(user_id=user_id, category='community_escalation')
    for row in rows:
        meta = safe_json_loads(row.meta, {})
        if isinstance(meta, dict):
            key = (meta.get('pair_hash'), meta.get('relay_stage'), meta.get('status_date'))
            seen.add((*key, meta.get('round_hash')))
            if meta.get('help_flag') is True and 'round_hash' not in meta:
                legacy.add(key)
    return seen, legacy


def _open_request(status, index):
    """仅在原日有本轮事件依据时用于自动升级和站内提醒。"""
    day = index.get((status.pair_id, status.status_date))
    if day and day.open and day.request.created_at:
        stamp = ensure_utc_aware(day.request.created_at)
        if stamp.astimezone(LOCAL).date() == status.status_date:
            return day
    return None


def _notice_key(status, through, index):
    if status.status_date > through or _relay_stage_rank(status.relay_stage) < _relay_stage_rank('backup'):
        return None
    if status.help_flag:
        if not _open_request(status, index):
            return None
        round_hash = help_notification_hash(status, index)
        if not round_hash:
            return None
    elif status.closed_at or status.status_date != through:
        return None
    else:
        round_hash = None
    return pair_hash(status.pair_id), status.relay_stage, status.status_date.isoformat(), round_hash


def _notify_community_escalation(statuses, status_date):
    """只给仍有管辖权限的社区账号写去重站内提醒，绝不转发外部消息。"""
    if not statuses or not (has_app_context() and current_app.config.get('FEATURE_NOTIFICATIONS')):
        return 0
    candidates = [s for s in statuses if s and _relay_stage_rank(s.relay_stage) >= _relay_stage_rank('backup')]
    index = help_status_index(candidates)
    by_community = {}
    for status in candidates:
        key = _notice_key(status, status_date, index)
        if key and status.community_code:
            day = index.get((status.pair_id, status.status_date))
            first = bool(day and day.attempts == 1)
            by_community.setdefault(status.community_code, {})[_relay_key(status)] = (key, first)

    sent_count = 0
    for code, requests in by_community.items():
        recipients = db.session.query(User.id).filter_by(role='community', authorized_community=code).all()
        if not recipients:
            continue
        try:
            action_url = url_for('user.community_detail', community_code=code)
        except RuntimeError:
            action_url = f'/community/{code}'
        for user in recipients:
            seen, legacy = _community_notification_keys(user.id)
            for identity, (key, first) in requests.items():
                # 旧版提醒没有轮次标记，只有首轮沿用原去重记录。
                if key in seen or (first and key[:3] in legacy):
                    continue
                # 每条站内提醒单独提交。按家庭、接收人的顺序锁定后重查授权、轮次和去重键。
                locked = _locked_relay_statuses({identity})
                recipient = db.session.query(User.id).filter_by(
                    id=user.id, role='community', authorized_community=code,
                ).with_for_update().first()
                latest = _notice_key(locked[0], status_date, help_status_index(locked)) if locked else None
                seen, legacy = _community_notification_keys(user.id)
                if not recipient or latest != key or key in seen or (first and key[:3] in legacy):
                    db.session.commit()
                    continue
                p_hash, stage, date_str, round_hash = key
                is_help = bool(round_hash)
                stage_label = RELAY_STAGE_LABELS[stage]
                created = create_notification(
                    user.id,
                    title='社区求助升级提醒' if is_help else '行动升级跟进提醒',
                    message=(f'{code} 配对（编号 {p_hash}）在 {date_str} 的'
                             f'{"求助" if is_help else "行动记录"}已升级至「{stage_label}」，请及时查看处理。'),
                    level=('danger' if (is_help or stage == 'emergency') else 'warning'),
                    category='community_escalation',
                    member_id=None,
                    action_url=action_url,
                    meta={
                        'type': 'community_escalation',
                        'community_code': code,
                        'pair_hash': p_hash,
                        'relay_stage': stage,
                        'status_date': date_str,
                        'help_flag': is_help,
                        'round_hash': round_hash,
                    },
                )
                if created is not None:
                    seen.add(key)
                    sent_count += 1
                else:
                    # 配额用尽时通知模块不提交，及时释放复核持有的锁。
                    db.session.commit()
    return sent_count


def _overdue(statuses, status_date, target_rank, now):
    candidates = [s for s in statuses if s.status_date <= status_date
                  and _relay_stage_rank(s.relay_stage) < target_rank]
    index = help_status_index(candidates)
    for status in candidates:
        if status.help_flag:
            # 旧日报只有标记时无法确定求助时刻，保留人工复核，不代用打开页面的时间。
            day = _open_request(status, index)
            if not day:
                continue
            created_at = day.request.created_at
        else:
            if status.status_date != status_date or status.closed_at or status.confirmed_at:
                continue
            created_at = status.created_at
        if created_at and now - ensure_utc_aware(created_at) > AUTO_ESCALATE_AFTER:
            yield status


def _auto_escalate_overdue_statuses(statuses, status_date, target_stage=AUTO_ESCALATE_STAGE, *,
                                     caregiver_id=None, notify=True):
    """普通未自报仅看当日。跨夜求助使用原业务日、最新一轮事件和现有时限。"""
    target_rank = _relay_stage_rank(target_stage)
    keys = {_relay_key(s) for s in _overdue(statuses, status_date, target_rank, utcnow())}
    if not keys:
        return 0
    locked = _locked_relay_statuses(keys, caregiver_id=caregiver_id)
    escalated = {}
    for status in _overdue(locked, status_date, target_rank, utcnow()):
        status.relay_stage = target_stage
        escalated.setdefault((status.community_code, status.status_date), []).append(status)
    db.session.commit()
    for (code, day), changed in escalated.items():
        # 重算日报不能顺带给同村其他家庭补发提醒。社区页已有按权限扫描的入口。
        _refresh_community_daily(code, day, notify=False)
        if notify:
            _notify_community_escalation(changed, day)
    return sum(map(len, escalated.values()))


def _build_recent_series(pair_id, days=7, *, end_date=None, risk_community=None):
    end_date = end_date or today_local()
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
        # 历史天气没有独立时效，不能拿来表示当前天气。地点已变更时，图表也不输出原分级。
        risk_label = (status.risk_level if status and risk_community and status.community_code == risk_community
                      and _risk_level_value(status.risk_level) else None)
        series.append({
            'date': day.strftime('%m-%d'),
            'risk_label': risk_label,
            'risk_value': _risk_level_value(risk_label) or None,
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
        suggestions.append('还有求助没处理完，请优先处理并回访。')
    pending = max(total_people - confirmed_count, 0)
    if pending > 0:
        suggestions.append(f'仍有{pending}户未确认，优先联系高风险家庭。')
    if extreme_count > 0:
        suggestions.append(f'极高风险{extreme_count}户，建议当天优先确认。')
    if high_count > 0:
        suggestions.append(f'高风险{high_count}户，建议当天上门或电话提醒。')
    if escalation_count > 0:
        suggestions.append('已有家庭转到社区，请安排人跟进并记下进展。')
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
    lines.append(f'做到了或者需要帮忙，点这里告诉我：{action_link}  短码：{pair.short_code}')
    return '\n'.join(lines)


def _build_community_message(community_code, risk_label, resources, *, heat_result=None):
    action_link = url_for('public.action_check', _external=True)
    lines = [
        '【社区天气行动提醒】',
        f'社区：{community_code}',
        f'今天的风险等级：{risk_label}',
        '今天可以做的事（不是医疗诊断或治疗建议）：'
    ]
    for item in _action_plan(risk_label, heat_result=heat_result):
        lines.append(f'- {item["title"]}：{item["detail"]}')
    if resources and 'heat' in ((heat_result or {}).get('active_hazards') or []):
        lines.append('可以去的避暑地点（出发前先问清开没开门）：')
        for item in resources[:3]:
            name_line = f'- {item.name}'
            if item.address_hint:
                name_line += f'（{item.address_hint}）'
            lines.append(name_line)
    lines.append(f'确认和求助：{action_link}')
    lines.append('如需帮助请联系社区服务人员。')
    return '\n'.join(lines)


def _build_announce_message(title, location, risk_label, actions, extra_lines=None, updated_at=None):
    if updated_at is None:
        updated_at = now_local()
    lines = [
        f'【{title}】',
        f'地点：{location}',
        f'今天的风险等级：{risk_label}'
    ]
    if extra_lines:
        lines.extend(extra_lines)
    if actions:
        lines.append('今天可以做的事：')
        for item in actions[:3]:
            lines.append(f'- {item["title"]}：{item["detail"]}')
    lines.append('使用说明：')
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
    pair_ids = _community_pair_ids([community_code])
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
        return f'还有{open_help}次求助没处理完，请尽快联系。'
    if escalated:
        return f'已有{escalated}个家庭转到社区，请优先安排跟进。'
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
    # 不同家庭可同时升级至同一社区、同一日。先锁日报，再统计，以免旧统计覆盖新进度。
    _begin_relay_write()
    query = CommunityDaily.query.filter_by(
        community_code=community_code, date=status_date,
    ).populate_existing().with_for_update()
    record = query.first()
    if not record:
        try:
            with db.session.begin_nested():
                record = CommunityDaily(community_code=community_code, date=status_date)
                db.session.add(record)
                db.session.flush()
        except IntegrityError:
            # 没有可锁行时，另一个请求可能抢先新建日报。只接受同一唯一键的记录。
            record = query.one()
    pair_ids, statuses = _daily_inputs(community_code, status_date, _MISSING)
    _daily_totals(pair_ids, status_date, statuses, record)
    db.session.commit()
    if notify:
        _notify_community_escalation(statuses, status_date)

"""照护行动的每日状态、升级顺序、社区统计与配对历史。"""
import json
from collections.abc import Callable
from datetime import date, timedelta

from sqlalchemy import or_
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm.attributes import set_committed_value

from core.db_models import CommunityDaily, DailyStatus, Pair
from core.extensions import db
from core.time_utils import ensure_utc_aware, today_local, utcnow
from services.care_guidance import HEAT_RISK_LABELS, risk_level_value
from utils.parsers import safe_json_loads

RELAY_STAGE_ORDER = ['none', 'caregiver', 'backup', 'community', 'emergency']

RELAY_STAGE_LABELS = {
    'caregiver': '家属',
    'backup': '备选联系人',
    'community': '社区',
    'emergency': '紧急'
}

AUTO_ESCALATE_AFTER = timedelta(hours=2)

AUTO_ESCALATE_STAGE = 'backup'


def find_daily_status(pair_id: int, status_date: date) -> DailyStatus | None:
    return DailyStatus.query.filter_by(pair_id=pair_id, status_date=status_date).first()


def _insert_daily_status(pair, status_date, risk_level):
    """只处理配对与日期的重复登记，所有写入均属于调用方的事务。"""
    table = DailyStatus.__table__
    values = dict(pair_id=pair.id, status_date=status_date, community_code=pair.community_code,
                  risk_level=risk_level)
    connection = db.session.connection()
    insert = {'sqlite': sqlite.insert, 'postgresql': postgresql.insert}.get(connection.dialect.name)
    if insert is None:
        # 其他方言保留普通插入，实际写入失败时由调用方处理。
        connection.execute(table.insert(), values)
        return True
    statement = insert(table).on_conflict_do_nothing(index_elements=[table.c.pair_id, table.c.status_date])
    if connection.dialect.insert_returning:
        return connection.execute(statement.returning(table.c.id), values).scalar_one_or_none() is not None
    # 旧版 SQLite 没有 RETURNING，单行 INSERT 直接返回写入行数。
    return connection.execute(statement, values).rowcount == 1


def get_or_create_daily_status(
    pair: Pair,
    status_date: date,
    *,
    available_risk: str | None = None,
    load_initial_risk: Callable[[Pair], str | None] | None = None,
) -> tuple[DailyStatus, bool]:
    """已知风险可补空，延迟取风险仅用于首次登记。提交或回滚由调用入口负责。"""
    status = find_daily_status(pair.id, status_date)
    created = False
    if status is None:
        initial_risk = available_risk
        if initial_risk is None and load_initial_risk is not None:
            initial_risk = load_initial_risk(pair)
        created = _insert_daily_status(pair, status_date, initial_risk)
        status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).one()
    # 抢先登记的行沿用已有快照；只有调用方明确提供的风险可以补空。
    if available_risk and not status.risk_level:
        table = DailyStatus.__table__
        fill = table.update().where(
            table.c.id == status.id, or_(table.c.risk_level.is_(None), table.c.risk_level == ''),
        ).values(risk_level=available_risk)
        if db.session.connection().execute(fill).rowcount == 1:
            # 数据库已写入，避免提交时 ORM 再做一次无条件更新。
            set_committed_value(status, 'risk_level', available_risk)
        else:
            # 仅核对风险，保留本会话尚未提交的行动和备注。
            db.session.refresh(status, attribute_names=['risk_level'])
    return status, created


def relay_stage_rank(stage):
    if not stage:
        return 0
    try:
        return RELAY_STAGE_ORDER.index(stage)
    except ValueError:
        return 0


def auto_escalate_overdue_statuses(statuses, status_date, target_stage=AUTO_ESCALATE_STAGE):
    if not statuses:
        return 0
    now = utcnow()
    target_rank = relay_stage_rank(target_stage)
    updated_communities = set()
    updated_count = 0
    for status in statuses:
        if status.confirmed_at:
            continue
        if not status.created_at:
            continue
        # 确保从数据库读取的 datetime 是 UTC aware 的
        if now - ensure_utc_aware(status.created_at) <= AUTO_ESCALATE_AFTER:
            continue
        if relay_stage_rank(status.relay_stage) >= target_rank:
            continue
        status.relay_stage = target_stage
        updated_communities.add(status.community_code)
        updated_count += 1
    if updated_communities:
        db.session.commit()
        for code in updated_communities:
            refresh_community_daily(code, status_date)
    return updated_count


def recent_pair_series(pair_id, days=7):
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
            'risk_value': risk_level_value(risk_label),
            'confirmed': 1 if status and status.confirmed_at else 0
        })
    return series


_MISSING = object()


def community_snapshot(community_code, status_date, record=_MISSING):
    active_pairs = Pair.query.filter_by(status='active', community_code=community_code)
    if record is _MISSING:
        record = CommunityDaily.query.filter_by(
            community_code=community_code,
            date=status_date
        ).first()
    total_people = active_pairs.count()
    statuses = DailyStatus.query.filter(
        DailyStatus.community_code == community_code,
        DailyStatus.status_date == status_date,
        DailyStatus.pair_id.in_(active_pairs.with_entities(Pair.id).statement),
    ).all()
    return _summarize_statuses(total_people, statuses, record)


def dashboard_activity(community_codes, status_date):
    """仅处理已授权社区。保留登记当日的跟进记录，按当前活跃成员计算快照。"""
    if not community_codes:
        return {}
    statuses = DailyStatus.query.join(Pair, Pair.id == DailyStatus.pair_id).filter(
        DailyStatus.community_code.in_(community_codes),
        DailyStatus.status_date == status_date,
        Pair.status == 'active',
    ).all()
    auto_escalate_overdue_statuses(statuses, status_date)
    by_code: dict[str, list[DailyStatus]] = {code: [] for code in community_codes}
    for status in statuses:
        by_code[status.community_code].append(status)

    # 升级可能刷新日报，必须在升级后读取。转出成员的旧记录仍归登记社区展示。
    records = {row.community_code: row for row in CommunityDaily.query.filter(
        CommunityDaily.community_code.in_(community_codes),
        CommunityDaily.date == status_date,
    )}
    members: dict[str, set[int]] = {code: set() for code in community_codes}
    for code, pair_id in Pair.query.with_entities(Pair.community_code, Pair.id).filter(
        Pair.community_code.in_(community_codes), Pair.status == 'active',
    ):
        members[code].add(pair_id)
    return {
        code: (rows, _member_snapshot(members[code], rows, records.get(code)))
        for code, rows in by_code.items()
    }


def _member_snapshot(member_ids, rows, record=None):
    statuses = [row for row in rows if row.pair_id in member_ids]
    return _summarize_statuses(len(member_ids), statuses, record)


def _contact_summary(total_people, confirmed_count, help_count, escalation_count):
    """求助和跟进可以重叠。转到备选联系人阶段也不能推断社区已经接手。"""
    if total_people <= 0:
        return '当天没有有效照护关系。'
    notices = []
    if help_count > 0:
        notices.append(f'{help_count} 组有求助记录。')
    if escalation_count > 0:
        notices.append(f'{escalation_count} 组标为需要跟进。')
    if notices:
        return ''.join(notices) + '请先核对联系情况。'
    pending = total_people - confirmed_count
    if pending > 0:
        return f'还有 {pending} 组没有提交确认。'
    return '各组都提交了确认。'


def _summarize_statuses(total_people, statuses, record=None):
    confirmed_count = sum(1 for s in statuses if s.confirmed_at)
    help_count = sum(1 for s in statuses if s.help_flag)
    flag_count = sum(
        1 for s in statuses if relay_stage_rank(s.relay_stage) >= relay_stage_rank(AUTO_ESCALATE_STAGE)
    )
    contact_summary = _contact_summary(total_people, confirmed_count, help_count, flag_count)
    if record:
        risk_dist = safe_json_loads(record.risk_distribution, {})
        for label in HEAT_RISK_LABELS.values():
            risk_dist.setdefault(label, 0)
        summary = record.outreach_summary or ''
    else:
        summary = contact_summary
        risk_dist = dict.fromkeys(HEAT_RISK_LABELS.values(), 0)
        for status in statuses:
            if status.risk_level in risk_dist:
                risk_dist[status.risk_level] += 1

    confirm_rate = (confirmed_count / total_people) if total_people else 0
    escalation_rate = (flag_count / total_people) if total_people else 0
    help_rate = (help_count / total_people) if total_people else 0
    return {
        'total_people': total_people,
        'rate_counts': {'confirmation': confirmed_count, 'escalation': flag_count, 'help': help_count},
        'confirm_rate': round(confirm_rate, 4),
        'escalation_rate': round(escalation_rate, 4),
        'risk_distribution': risk_dist,
        'outreach_summary': summary,
        'contact_summary': contact_summary,
        'help_rate': round(help_rate, 4),
        'flag_count': flag_count
    }


def refresh_community_daily(community_code, status_date, *, member_ids=None, commit=True):
    """网页按当前活跃配对更新；批处理按本轮选中的成员统一提交。"""
    if member_ids is None:
        snapshot = community_snapshot(community_code, status_date, record=None)
    else:
        rows = DailyStatus.query.filter_by(community_code=community_code, status_date=status_date)
        snapshot = _member_snapshot(member_ids, rows)
    record = CommunityDaily.query.filter_by(
        community_code=community_code,
        date=status_date
    ).first()
    if not record:
        record = CommunityDaily(community_code=community_code, date=status_date)
        db.session.add(record)
    record.total_people = snapshot['total_people']
    record.confirm_rate = snapshot['confirm_rate']
    record.escalation_rate = snapshot['escalation_rate']
    record.risk_distribution = json.dumps(snapshot['risk_distribution'], ensure_ascii=False)
    record.outreach_summary = snapshot['outreach_summary']
    if commit:
        db.session.commit()

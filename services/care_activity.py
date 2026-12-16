"""照护行动的升级顺序、每日统计与按配对读取的历史序列。"""
import json
from datetime import timedelta

from core.db_models import CommunityDaily, DailyStatus, Pair
from core.extensions import db
from core.time_utils import ensure_utc_aware, today_local, utcnow
from services.care_guidance import HEAT_RISK_LABELS, risk_level_value
from utils.parsers import safe_json_loads

RELAY_STAGE_ORDER = ['none', 'caregiver', 'backup', 'community', 'emergency']

RELAY_STAGE_LABELS = {
    'caregiver': '照护人',
    'backup': '备选联系人',
    'community': '社区',
    'emergency': '紧急'
}

AUTO_ESCALATE_AFTER = timedelta(hours=2)

AUTO_ESCALATE_STAGE = 'backup'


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


def community_snapshot(community_code, status_date, record=_MISSING, statuses=_MISSING):
    active_pairs = Pair.query.filter_by(status='active', community_code=community_code)
    if record is _MISSING:
        record = CommunityDaily.query.filter_by(
            community_code=community_code,
            date=status_date
        ).first()
    if statuses is _MISSING:
        total_people = active_pairs.count()
        statuses = DailyStatus.query.filter(
            DailyStatus.community_code == community_code,
            DailyStatus.status_date == status_date,
            DailyStatus.pair_id.in_(active_pairs.with_entities(Pair.id).statement),
        ).all()
    else:
        active_ids = {row.id for row in active_pairs.with_entities(Pair.id)}
        statuses = [status for status in statuses if status.pair_id in active_ids]
        total_people = len(active_ids)
    return _summarize_statuses(total_people, statuses, record)


def _summarize_statuses(total_people, statuses, record=None):
    confirmed_count = sum(1 for s in statuses if s.confirmed_at)
    help_count = sum(1 for s in statuses if s.help_flag)
    flag_count = sum(
        1 for s in statuses if relay_stage_rank(s.relay_stage) >= relay_stage_rank(AUTO_ESCALATE_STAGE)
    )
    if record:
        risk_dist = safe_json_loads(record.risk_distribution, {})
        for label in HEAT_RISK_LABELS.values():
            risk_dist.setdefault(label, 0)
        summary = record.outreach_summary or ''
    else:
        risk_dist = dict.fromkeys(HEAT_RISK_LABELS.values(), 0)
        for status in statuses:
            if status.risk_level in risk_dist:
                risk_dist[status.risk_level] += 1

        if total_people <= 0:
            summary = '暂无可用行动数据。'
        else:
            pending = total_people - confirmed_count
            if flag_count > 0:
                summary = f'已有{flag_count}个家庭进入升级链，优先安排社区跟进。'
            elif help_count > 0:
                summary = f'已有{help_count}个家庭发出求助，请尽快联系。'
            elif pending > 0:
                summary = f'仍有{pending}个家庭未确认，建议分批提醒。'
            else:
                summary = '全部家庭已完成确认，继续关注高温变化。'

    confirm_rate = (confirmed_count / total_people) if total_people else 0
    escalation_rate = (flag_count / total_people) if total_people else 0
    help_rate = (help_count / total_people) if total_people else 0
    return {
        'total_people': total_people,
        'confirm_rate': round(confirm_rate, 4),
        'escalation_rate': round(escalation_rate, 4),
        'risk_distribution': risk_dist,
        'outreach_summary': summary,
        'help_rate': round(help_rate, 4),
        'flag_count': flag_count
    }


def refresh_community_daily(community_code, status_date, *, member_ids=None, commit=True):
    """网页按当前活跃配对更新；批处理按本轮选中的成员统一提交。"""
    if member_ids is None:
        snapshot = community_snapshot(community_code, status_date, record=None)
    else:
        rows = DailyStatus.query.filter_by(community_code=community_code, status_date=status_date)
        snapshot = _summarize_statuses(len(member_ids), [row for row in rows if row.pair_id in member_ids])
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

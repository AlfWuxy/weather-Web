"""试点看板与 CSV 使用同一套计入条件，禁止输出自由文本。"""
import hmac
import json

from flask import current_app
from sqlalchemy import false, inspect, literal_column

from core.analytics_privacy import sanitize_analytics_meta
from core.db_models import AlertDelivery, Community, FamilyMember, Pair, UsageEvent, User
from core.extensions import db
from core.time_utils import utc_to_local_date
from core.usage import PILOT_EVENT_TYPES

_SOURCES = frozenset({'web', 'miniprogram', 'cron', 'system'})

_EVENT_TYPES = PILOT_EVENT_TYPES | {'settings_updated'}


class UnverifiedPilotData(ValueError):
    """上层只返回固定错误说明，不回显原始记录。"""


def _qa_marker(column):
    # 下划线是字面量，不把正常的 qa 开头账号统统排除。
    value = db.func.coalesce(column, '')
    for separator in ('\t', '\n', '\r', '\u3000', '\u00a0'):
        value = db.func.replace(value, separator, ' ')
    return db.func.lower(db.func.substr(db.func.trim(value), 1, 3)) == 'qa_'


def _test_pair():
    marks = [_qa_marker(field) for field in (Pair.elder_code, Pair.community_code, Pair.location_query)]
    # 两条发布线的表结构不一。旧库没有标记列，已有列则只准明确的 false。
    columns = inspect(db.session.connection()).get_columns(Pair.__tablename__)
    if any(c['name'].casefold() == 'is_test' for c in columns):
        marks.append(literal_column('pairs.is_test').is_not(false()))
    return db.or_(*marks)


class PilotScope:
    """关联记录只统计有效关系。未记关系编号的事件不能拆分同账号下的测试操作。"""

    def __init__(self):
        configured = str(current_app.config.get('ANALYTICS_TEST_USER_IDS', '')).replace(',', ' ').split()
        if any(not s.isascii() or not s.isdecimal() or len(s) > 19 or int(s) > 2**63 - 1
               for s in configured):
            raise UnverifiedPilotData
        flagged = _test_pair()
        self.excluded = {int(s) for s in configured}
        self.excluded.update(uid for uid, in db.session.query(User.id).filter(_qa_marker(User.username)))
        test_owners = db.select(Pair.caregiver_id).where(flagged)
        accounts = db.select(User.id).where(User.id.notin_(self.excluded))
        self.pairs = Pair.query.filter(Pair.status == 'active', ~flagged, Pair.caregiver_id.in_(accounts))
        pair_ids = self.pairs.with_entities(Pair.id).statement
        members = db.select(FamilyMember.id).where(FamilyMember.user_id.in_(accounts))

        def eligible(model):
            # 匿名事件可以计次数，不补造任何账号或关系。孤立引用不得改作匿名事件。
            return db.and_(
                db.or_(model.user_id.is_(None), model.user_id.in_(accounts)),
                db.or_(
                    model.pair_id.in_(pair_ids),
                    db.and_(model.pair_id.is_(None),
                            db.or_(model.user_id.is_(None), model.user_id.notin_(test_owners))),
                ),
            )

        self.events = UsageEvent.query.filter(
            eligible(UsageEvent),
            db.or_(UsageEvent.member_id.is_(None), UsageEvent.member_id.in_(members)),
        )
        self.deliveries = AlertDelivery.query.filter(eligible(AlertDelivery))
        self.communities = db.select(User.authorized_community).where(
            User.id.in_(accounts), User.role == 'community', User.authorized_community.isnot(None)
        )

    def location_coverage(self, minimum):
        # community_code 曾由自由地址截取得到，只展示在册且已有明确管理授权的社区名。
        count = db.func.count(Pair.id)
        rows = self.pairs.with_entities(Community.name, count).join(
            Community, Community.name == Pair.community_code
        ).filter(
            Community.name.in_(self.communities), Community.name != '',
        ).group_by(Community.name).having(count >= minimum).order_by(
            count.desc(), Community.name.asc()
        ).limit(20)
        return [{'location': name, 'count': total} for name, total in rows]

    def usage_since(self, start, end):
        return self.events.filter(
            UsageEvent.created_at.between(start, end),
            UsageEvent.event_type.in_(_EVENT_TYPES),
            UsageEvent.source.in_(_SOURCES),
        )


def _unique_keys(items):
    result = {}
    for key, value in items:
        if key in result:
            raise UnverifiedPilotData
        result[key] = value
    return result


def _verified_event(event):
    if event.event_type not in _EVENT_TYPES or event.source not in _SOURCES:
        raise UnverifiedPilotData
    if event.meta_json is not None:
        # 旧记录不能靠丢掉未知键“洗白”。多余字段、类型错误或嵌套的自由文本会阻止整份导出。
        try:
            if not isinstance(event.meta_json, str) or len(event.meta_json) > 2048:
                raise UnverifiedPilotData
            meta = json.loads(event.meta_json, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            raise UnverifiedPilotData from None
        # 旧表单曾按长度上限保存统计值。只校验旧值，报表只计次数。
        if isinstance(meta, dict) and 'difficulty_len' in meta:
            length = meta.pop('difficulty_len')
            if event.event_type != 'feedback_submitted' or type(length) is not int or not 0 <= length <= 500:
                raise UnverifiedPilotData
        if not isinstance(meta, dict) or (sanitize_analytics_meta(event.event_type, meta) or {}) != meta:
            raise UnverifiedPilotData
    local_date = utc_to_local_date(event.created_at)
    if local_date is None:
        raise UnverifiedPilotData
    return local_date.isoformat(), event.event_type, event.source


def _pair_hash(pair_id):
    if pair_id is None:
        return ''
    key = current_app.config.get('SECRET_KEY')
    if (not isinstance(key, (str, bytes)) or not key.strip()
            or current_app.config.get('SECRET_KEY_IS_GENERATED') or pair_id <= 0):
        raise UnverifiedPilotData
    if isinstance(key, str):
        key = key.encode('utf-8')
    # 独立用途标签，不能与登录、绑定或短码摘要串联。
    payload = f'yilao:pilot:pair:v1:{pair_id}'.encode('ascii')
    return hmac.digest(key, payload, 'sha256').hex()[:32]


def pilot_counts(scope, start, end):
    """先核实整个窗口，再生成 CSV；任何一条异常都不返回部分文件。"""
    events = scope.events.filter(UsageEvent.created_at.between(start, end)).with_entities(
        UsageEvent.created_at, UsageEvent.event_type, UsageEvent.source, UsageEvent.meta_json, UsageEvent.pair_id
    )
    buckets = {}
    for event in events.yield_per(500):
        group = _verified_event(event) + (_pair_hash(event.pair_id),)
        buckets[group] = buckets.get(group, 0) + 1
    return [(*key, value) for key, value in sorted(buckets.items())]

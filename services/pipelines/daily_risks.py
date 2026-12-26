"""批量补齐配对日报的风险等级，不改照护登记与求助字段。"""
from sqlalchemy import bindparam, or_, select
from sqlalchemy.exc import IntegrityError

from core.db_models import DailyStatus
from core.extensions import db

# 日期和风险等级也会绑定参数，为 SQLite 的参数上限留余量。
_BATCH_SIZE = 500


class DailyRiskPlan:
    """采集时选定本社区的候选，全部社区采集后在原事务中按当时的行状态写入。"""

    def __init__(self, pair_ids, *, day, community, risk_level, overwrite):
        table = DailyStatus.__table__
        keys = (table.c.status_date == day, table.c.pair_id.in_(bindparam('ids', expanding=True)))
        if overwrite:
            needs_change = table.c.risk_level.is_distinct_from(risk_level)
        else:
            needs_change = or_(table.c.risk_level.is_(None), table.c.risk_level == '')
        self._select = select(table.c.pair_id, needs_change).where(*keys)
        self._update = table.update().where(*keys, needs_change).values(risk_level=risk_level)
        self._defaults = dict(status_date=day, community_code=community, risk_level=risk_level)
        self._overwrite = overwrite

        db.session.flush()
        self._batches = []
        self._counted = 0
        for start in range(0, len(pair_ids), _BATCH_SIZE):
            members = set(pair_ids[start:start + _BATCH_SIZE])
            candidates, missing = self._split(members)
            # 旧接口的显式覆盖连同风险也计入总数，但不应因此改动更新时间。
            if overwrite:
                self._counted += len(members) - len(missing)
            if candidates or missing:
                self._batches.append((candidates, missing))

    def _split(self, members):
        rows = db.session.connection().execute(self._select, {'ids': sorted(members)})
        existing = dict(rows.all())
        return sorted(key for key, eligible in existing.items() if eligible), members.difference(existing)

    def apply(self):
        """只更新采集时选中的成员。并发新增或确认过的行仍须满足覆盖条件。"""
        updated = self._counted
        conn = db.session.connection()
        for candidates, missing in self._batches:
            while candidates or missing:
                # 有新增行时，即使没有候选，条件 UPDATE 也为 SQLite 保存点开启外层事务。
                changed = conn.execute(self._update, {'ids': candidates}).rowcount
                if not self._overwrite:
                    updated += changed
                if not missing:
                    break
                try:
                    with conn.begin_nested():
                        conn.execute(DailyStatus.__table__.insert(), [
                            dict(pair_id=key, **self._defaults) for key in sorted(missing)
                        ])
                except IntegrityError:
                    # 同键被照护端抢先登记时只重试剩余行。没有同键冲突就交给外层回滚。
                    previous = len(missing)
                    candidates, missing = self._split(missing)
                    if len(missing) == previous:
                        raise
                    if self._overwrite:
                        updated += previous - len(missing)
                else:
                    updated += len(missing)
                    break
        return updated

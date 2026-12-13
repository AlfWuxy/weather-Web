"""按固定提前期、固定报告延迟和唯一目标日比较门诊准备规则。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import math

from core.clinic_counts import DEFAULT_PROB, PRIMARY_EVENT, SECONDARY_EVENT
from core.heat_inputs import LOCAL, parse_stamp
from core.time_utils import utcnow


@dataclass(frozen=True)
class Trial:
    target: date
    lead: int
    delay: int
    actual: int | None
    p_ge_5: float | None
    p_ge_6: float | None
    score_as_of: datetime | None = None


def _prob(value):
    return type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(value)


def score_timestamp(raw, end):
    """实收评分不得早于末个目标日结束，也不得使用未来时刻。"""
    stamp = parse_stamp(raw)
    if (not stamp or type(end) is not date or end == date.max or stamp > utcnow()
            or stamp < datetime.combine(end + timedelta(days=1), time(0), LOCAL)):
        raise ValueError("score_clock")
    return stamp


def _check_rows(rows):
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ValueError("empty_trials")
    for i, row in enumerate(rows):
        if (type(row) is not Trial or type(row.target) is not date
                or type(row.lead) is not int or not 0 <= row.lead <= 6
                or type(row.delay) is not int or row.delay not in (1, 3)
                or (row.actual is not None and (type(row.actual) is not int or not 0 <= row.actual <= 10000))):
            raise ValueError("trial_fields")
        if row.score_as_of is not None and (type(row.score_as_of) is not datetime
                                            or row.score_as_of.utcoffset() is None):
            raise ValueError("score_clock")
        if (row.lead != rows[0].lead or row.delay != rows[0].delay
                or row.score_as_of != rows[0].score_as_of
                or (i and row.target - rows[i - 1].target != timedelta(days=1))):
            raise ValueError("calendar_or_lead")
        if (row.p_ge_5 is not None or row.p_ge_6 is not None) and not (
            _prob(row.p_ge_5) and _prob(row.p_ge_6) and row.p_ge_6 <= row.p_ge_5
        ):
            raise ValueError("probability_fields")
    if rows[0].score_as_of is not None:
        score_timestamp(rows[0].score_as_of, rows[-1].target)


def _ratio(a, b):
    return a / b if b else None


def threshold_report(rows, *, event=PRIMARY_EVENT, threshold=DEFAULT_PROB):
    """在同一固定阈值下计算矩阵和指标，未预报、未登记两种缺失分开。"""
    _check_rows(rows)
    if (type(event) is not int or event not in (PRIMARY_EVENT, SECONDARY_EVENT)
            or not _prob(threshold) or not 0 < threshold < 1):
        raise ValueError("event_or_cutoff")
    tp = fp = fn = tn = no_score = positives_without_score = unlabelled = unlabelled_alarm = 0
    brier = []
    for row in rows:
        p = row.p_ge_6 if event == PRIMARY_EVENT else row.p_ge_5
        if row.actual is None:
            unlabelled += 1
            unlabelled_alarm += int(p is not None and p >= threshold)
        if p is None:
            no_score += 1
            positives_without_score += int(row.actual is not None and row.actual >= event)
        if p is None or row.actual is None:
            continue
        actual = row.actual >= event
        brier.append((p - actual) ** 2)
        if p >= threshold:
            tp += int(actual)
            fp += int(not actual)
        else:
            fn += int(actual)
            tn += int(not actual)
    matched = tp + fp + fn + tn
    actions = tp + fp
    # 未出结果按未发出准备提示处理。对结局未知日只给极端赋值下的识别界，不作随机缺失假设。
    all_actions = actions + unlabelled_alarm
    positives_known = tp + fn + positives_without_score
    missed_unknown = unlabelled - unlabelled_alarm
    prec = [_ratio(tp, all_actions), _ratio(tp + unlabelled_alarm, all_actions)]
    recall = [_ratio(tp, positives_known + missed_unknown),
              _ratio(tp + unlabelled_alarm, positives_known + unlabelled_alarm)]
    # 如果分母可能为零，仍能给出“至少有一个阳性”条件下的极值。
    if positives_known == 0:
        if unlabelled_alarm and not missed_unknown:
            recall[0] = 1.0
        elif missed_unknown and not unlabelled_alarm:
            recall[1] = 0.0
    # 成本损失比假设等于本次触发概率线。只算完整配对的决策日。
    cost = actions * threshold + fn
    reference = min(matched * threshold, tp + fn)
    return dict(
        event=event, threshold=threshold, lead=rows[0].lead, delay=rows[0].delay, days=len(rows),
        clock="received" if rows[0].score_as_of else "simulation",
        score_as_of=rows[0].score_as_of.isoformat() if rows[0].score_as_of else None,
        matched=matched, unknown_outcome=unlabelled, unknown_triggered=unlabelled_alarm,
        no_prediction=no_score, positives_without_prediction=positives_without_score,
        triggered_days=all_actions, known_positives=positives_known,
        precision_bounds=prec, recall_bounds=recall,
        tp=tp, fp=fp, fn=fn, tn=tn, precision=_ratio(tp, actions), recall=_ratio(tp, tp + fn),
        recall_all_known=_ratio(tp, tp + fn + positives_without_score),
        f2=_ratio(5 * tp, 5 * tp + fp + 4 * fn), brier=_ratio(math.fsum(brier), matched),
        assumed_cost_per_day=_ratio(cost, matched),
        savings_vs_best_constant_per_day=_ratio(reference - cost, matched),
    )


def frozen_threshold_report(rows, *, event, candidate, lower, upper):
    """寻优候选值只作对照。冻结后必须再以新阈值逐日计数。"""
    if not all(_prob(x) and 0 < x < 1 for x in (candidate, lower, upper)) or lower > upper:
        raise ValueError("limits")
    decision = min(upper, max(lower, candidate))
    return dict(candidate=threshold_report(rows, event=event, threshold=candidate),
                frozen=threshold_report(rows, event=event, threshold=decision))

"""滚动回放已核验的机构日汇总。禁止自动读取病历、个人标识或当前天气。"""
from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta
import json
import math
from pathlib import Path
import sys

if __package__ in ("", None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import clinic_counts as model
from core.clinic_evaluation import Trial, score_timestamp, threshold_report
from core.heat_inputs import LOCAL
from services.clinic_projection import Schedule
from services.forecast_service import ForecastService


def evaluate(schedule, begin, end, *, clock="simulation", score_as_of=None):
    """每个目标日只作一次决定。决策钟假设和上线时钟不得混用。"""
    if (type(schedule) is not Schedule or type(begin) is not date
            or type(end) is not date or not model.START <= begin <= end
            or end > schedule.panel.target(len(schedule.panel.counts) - 1)):
        raise ValueError("replay_calendar")
    if clock != ("simulation" if schedule.replay else "received"):
        raise ValueError("archive_clock_mismatch")
    if schedule.replay and score_as_of is not None:
        raise ValueError("simulation_has_no_receipts")
    final_at = None if schedule.replay else score_timestamp(score_as_of, end)
    service = ForecastService()
    if not service.protocol_matches:
        raise ValueError("protocol_mismatch")
    rows = []
    lead, delay = schedule.panel.lead, schedule.panel.delay
    target = begin
    while target <= end:
        at = datetime.combine(target - timedelta(days=lead), time(model.DECISION_HOUR), LOCAL)
        estimate = service.forecast_clinic_day(target, lead, as_of=at, replay=schedule,
                                               archive_clock=clock)
        if estimate.get("status") == ("research" if schedule.replay else "review_only"):
            if estimate["clock"] != clock or estimate["target"] != target.isoformat() or (
                estimate["cutoff"] != (target - timedelta(days=lead + delay)).isoformat()
            ):
                raise ValueError("decision_mismatch")
        elif estimate.get("reason") not in (
            "recent_or_weather_gap", "history_short", "outside_numeric_support",
            "no_positive_training_count", "fit_not_converged",
        ):
            raise ValueError("model_unavailable")
        # 评分可等待迟报。不得把评分可见性传入当日拟合。
        i = (target - model.START).days
        observed = schedule.panel.counts[i]
        reported = schedule.reported_at[i]
        if not schedule.replay and (reported is None or reported > final_at):
            observed = math.nan
        rows.append(Trial(target, lead, delay, int(observed) if math.isfinite(observed) else None,
                          estimate["p_ge_5"], estimate["p_ge_6"], final_at))
        target += timedelta(days=1)
    return rows


def arguments():
    parser = argparse.ArgumentParser(description="输入受控日汇总及单次起报档案。每次只汇总一个提前期。")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--point-sha256", required=True)
    parser.add_argument("--begin", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--clock", choices=("simulation", "received"), default="simulation")
    parser.add_argument("--score-as-of", help="实收回放必填，指定结局评分截止时间，须带时区偏移")
    return parser.parse_args()


def checked_trials(args):
    if (args.archive.is_symlink() or args.archive.suffix != ".json"
            or not args.archive.is_file() or args.archive.stat().st_size > 8_000_000):
        raise ValueError("invalid_archive")
    schedule = Schedule.checked(args.archive.read_bytes(), args.sha256, args.point_sha256)
    rows = evaluate(schedule, args.begin, args.end, clock=args.clock, score_as_of=args.score_as_of)
    if len(rows) < 60 or threshold_report(rows)["matched"] < 60:
        raise ValueError("summary_support")
    return rows


def main():
    args = arguments()
    rows = checked_trials(args)
    print(json.dumps(dict(protocol=model.VERSION, clock=args.clock,
                          primary=threshold_report(rows),
                          secondary=threshold_report(rows, event=model.SECONDARY_EVENT)),
                     ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, ArithmeticError):
        raise SystemExit("日历、数据来源或模型条件未通过核验，未生成结果。") from None

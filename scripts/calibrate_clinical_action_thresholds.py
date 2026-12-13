"""预先给定的准备线敏感性分析。只输出汇总，不自动选线或写入服务配置。"""
from __future__ import annotations

import json
from pathlib import Path
import sys

if __package__ in ("", None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import clinic_counts as model
from core.clinic_evaluation import frozen_threshold_report, threshold_report
from scripts.backtest_forecast import arguments, checked_trials


def compare(rows):
    """事件始终是固定日人次。0.13/0.14 属于历史候选值，不能沿用旧样本指标。"""
    current = threshold_report(rows)
    return {
        "model": model.VERSION, "clock": current["clock"], "score_as_of": current["score_as_of"],
        "status": "development_only", "current_rule": current,
        "historical_line_examples": [
            frozen_threshold_report(rows, event=5, candidate=0.13, lower=0.20, upper=0.45),
            frozen_threshold_report(rows, event=6, candidate=0.14, lower=0.15, upper=0.35),
        ],
        "sensitivity": [
            threshold_report(rows, event=k, threshold=t)
            for k in (6, 5) for t in (0.13, 0.14, 0.15, 0.20, 0.30, 0.40)
        ],
    }


if __name__ == "__main__":
    try:
        print(json.dumps(compare(checked_trials(arguments())), ensure_ascii=False,
                         sort_keys=True, indent=2, allow_nan=False))
    except (ValueError, OSError, ArithmeticError):
        raise SystemExit("只接受已核验的完整开发日历，未生成或冻结阈值。") from None

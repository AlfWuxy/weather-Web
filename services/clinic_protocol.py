"""冻结计算规则，不在代码仓库保存病例、日人次、预测值或拟合参数。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from core import clinic_counts as model
from services.clinic_projection import DESCRIPTIVE_LIMIT, POINT_SHA256, PRODUCT, SCOPE

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "data" / "models" / "clinic_protocol_v3.json"


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode("utf8")).hexdigest()


def protocol():
    spec = {
        "start": str(model.START), "source_change": str(model.SWITCH), "scope": SCOPE,
        "design": model.DEFAULT_DESIGN, "version": model.VERSION, "weather_product": PRODUCT,
        "grid_digest": POINT_SHA256, "valid_hours": "local_00_to_23_with_offset",
        "no_weather_design": "source", "change_adjustment": "source_indicator_pooled_recent",
        "mean_temperature": "local_00_23_arithmetic_24h", "decision_hh": model.DECISION_HOUR, "origin_previous_hh": 20,
        "timezone": "Asia/Shanghai", "leads": list(range(7)), "allowed_delays": [1, 3],
        "count_visibility": "max_delay_floor_and_first_decision_at_or_after_receipt",
        "historical_windows": "as_of_each_own_decision",
        "late_weather": "excluded_for_that_target",
        "count_distribution": "Poisson", "penalty": model.PENALTY, "knots_c": model.KNOTS.tolist(),
        "recent_windows": [7, 21], "minimum_scale": list(model.MIN_SCALE),
        "warmup_days": model.WARMUP, "min_training_days": model.MIN_TRAIN,
        "event_min_visits": model.PRIMARY_EVENT, "secondary_min_visits": model.SECONDARY_EVENT,
        "review_line": model.DEFAULT_PROB,
    }
    payload = {"status": "development_only", "outcome_validation": False,
               "claim_ceiling": DESCRIPTIVE_LIMIT, "frozen_parameters": spec,
               "frozen_parameters_sha256": fingerprint(spec)}
    return dict(payload, integrity={"payload_sha256": fingerprint(payload)})


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate_key')
    return obj


def matches_code(path=None):
    """只核对当前代码约定。一个重新签过摘要的任意文件不能给自己授信。"""
    try:
        raw = Path(path or DEFAULT_PATH).read_bytes()
        if len(raw) > 16384:
            return False
        entry = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
        return fingerprint(entry) == fingerprint(protocol())
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return False

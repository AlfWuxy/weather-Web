"""机构日负荷的私有输入接口。网页、手机端及离线工具都不接收个人明细。

每个归档仅对应一个提前期和上报延迟。信任根是服务端另行核定的文件摘要，
不是文件内部自报的指纹。研究回放允许模拟收到时钟，常规请求不允许。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import hashlib
import hmac
import json
import math
import re
from types import MappingProxyType

import numpy as np

from core import clinic_counts as model
from core.heat_inputs import LOCAL, parse_stamp
from core.time_utils import utcnow

DAY = timedelta(days=1)
SCOPE = "duchang-single-service-60plus"
PRODUCT = "ecmwf-ifs-single-run"
# 冻结的公共研究格点与网站的县城实况点不同，地点摘要按原始经度、纬度写法计算。
POINT_SHA256 = "2cd88d02e0808dc265b18d6980f80650111d52c6a134e5735225786cd2a317be"
DESCRIPTIVE_LIMIT = (
    "单一机构 60 岁及以上日到诊人次的开发回放。阈值仅供核对排班。"
    "不能据此判断个人健康、全县诊量或干预效果。"
)
_SCHEMA = frozenset({
    "version", "scope", "clock", "product", "point_sha256", "lead", "delay", "rows",
})
_DAILY = frozenset({
    "date", "source", "count", "reported_at", "issued_at", "received_at", "valid_at", "temperature_c",
})
_DIGEST = re.compile("[0-9a-f]{64}")


def _require(test, code):
    if not test:
        raise ValueError(code)


def _dict(pairs):
    result = dict(pairs)
    _require(len(pairs) == len(result), "duplicate_key")
    return result


def _wall(day, hour):
    return datetime.combine(day, time(hour), LOCAL)


def _decode(raw, digest):
    _require(type(raw) is bytes and 0 < len(raw) <= 8_000_000, "archive_size")
    _require(type(digest) is str and _DIGEST.fullmatch(digest)
             and hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest), "archive_integrity")
    try:
        entry = json.loads(raw.decode("utf8"), object_pairs_hook=_dict)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("archive_format") from None
    _require(type(entry) is dict and entry.keys() == _SCHEMA, "archive_fields")
    return entry


def _checked_outcome(row, day, replay):
    """保留完整结局及首次确认时刻，另按决策日判断可见性。"""
    expected = "legacy" if day < model.SWITCH else "current"
    _require(row["source"] == expected, "registry_phase")
    value, reported = row["count"], row["reported_at"]
    if value is None:
        _require(reported is None, "unknown_with_time")
        return math.nan, None
    _require(type(value) is int and 0 <= value <= 10000, "count_value")
    if replay:
        _require(reported is None, "archive_clock_mixed")
        return value, None
    stamp = parse_stamp(reported)
    _require(stamp and stamp >= _wall(day + DAY, 0), "count_timestamp")
    return value, stamp


def _decision_index(stamp):
    """恰好七时可用，晚一微秒进入次日。日序以模型固定的本地起点计。"""
    if stamp is None:
        return math.nan
    delta = stamp - _wall(model.START, model.DECISION_HOUR)
    return delta.days + int(delta.seconds != 0 or delta.microseconds != 0)


def _checked_temperature(row, day, lead, replay):
    decision = _wall(day - lead * DAY, model.DECISION_HOUR)
    expected = _wall(day - (lead + 1) * DAY, 20)
    y = row["temperature_c"]
    if y is None:
        _require(row["issued_at"] is None and row["received_at"] is None
                 and row["valid_at"] is None, "empty_run")
        return math.nan
    _require(parse_stamp(row["issued_at"]) == expected, "run_origin")
    if replay:
        _require(row["received_at"] is None, "archive_clock_mixed")
    else:
        received = parse_stamp(row["received_at"])
        _require(received is not None and expected <= received, "run_timestamp")
    # 即使迟报也不能跳过原始列检查，整份归档禁止夹带自由文本。
    # 只有明确的目标日本地 00:00–23:00 序列，才能作为这个模型的日均。
    _require(type(y) is list and len(y) == 24 and all(
        type(t) in (float, int) and -90 <= t <= 60 for t in y
    ), "day_hours")
    stamps = row["valid_at"]
    _require(type(stamps) is list and len(stamps) == 24 and all(
        parse_stamp(stamp) == _wall(day, i) for i, stamp in enumerate(stamps)
    ), "hour_clock")
    if not replay and received > decision:
        return math.nan
    return float(np.mean(y, dtype=np.float64))


@dataclass(frozen=True)
class Schedule:
    panel: model.Panel
    replay: bool
    point_sha256: str
    digest: str
    reported_at: tuple = field(repr=False)

    @classmethod
    def checked(cls, raw, digest, point_sha256):
        """只能从已核定的封闭列日历构建。含预报、累计人次时戳，禁止插行与重排。"""
        src = _decode(raw, digest)
        _require(src["scope"] == SCOPE and src["version"] == model.VERSION
                 and src["product"] == PRODUCT, "archive_definition")
        _require(type(point_sha256) is str and point_sha256 == POINT_SHA256
                 and src["point_sha256"] == point_sha256, "weather_point")
        _require(src["clock"] in ("simulation", "received"), "evidence_clock")
        replay = src["clock"] == "simulation"
        lead, delay, rows = src["lead"], src["delay"], src["rows"]
        _require(type(lead) is int and 0 <= lead <= 6 and type(delay) is int and delay in (1, 3),
                 "offset")
        _require(type(rows) is list and model.WARMUP + model.MIN_TRAIN <= len(rows) <= 5000,
                 "archive_calendar")
        n = len(rows)
        counts, weather = np.empty(n), np.full((n, 15), np.nan)
        reports = []
        for i, row in enumerate(rows):
            d = model.START + DAY * i
            _require(isinstance(row, dict) and row.keys() == _DAILY and row["date"] == d.isoformat(),
                     "daily_fields_or_date")
            counts[i], stamp = _checked_outcome(row, d, replay)
            reports.append(stamp)
            weather[i, 0] = _checked_temperature(row, d, lead, replay)
        # 当前冻结方案只用目标日 24 小时均值。不填写任何缺失的滞后温度或降水。
        dates = np.arange(n)[:, None] - np.maximum(lead, np.arange(15)) - 1
        report_days = None if replay else np.array([_decision_index(stamp) for stamp in reports])
        panel = model.prepare(model.START, counts, weather, dates, np.full(n, np.nan), lead, delay,
                              report_days=report_days)
        return cls(panel, replay, point_sha256, digest, tuple(reports))

    def forecast(self, target, *, as_of):
        """目标日 Hh 的资料截止于 Hh 决策日 07:00，d1、d3 分开。"""
        _require(type(target) is date, "target")
        timestamp = parse_stamp(as_of)
        decision = _wall(target - self.panel.lead * DAY, model.DECISION_HOUR)
        _require(timestamp and decision <= timestamp < decision + DAY, "decision_window")
        i = (target - self.panel.start).days
        if not 0 <= i < len(self.panel.counts):
            return unavailable("calendar_missing")
        result = model.projection(self.panel, i)
        # 外部仅接收解释与结果，不含参与拟合的日人次或病例。
        answer = describe(result, decision, self.replay)
        # 对照只使用同一日历、近期负荷及换源指示，不使用任何气温。对照不替补主结果。
        reference = model.projection(self.panel, i, design="source")
        if reference["status"] == "ok":
            answer["comparison_no_weather"] = {
                "status": "research" if self.replay else "review_only",
                "point_estimate": round(reference["mean"], 2),
                "training_days": reference["training_days"],
                "p_ge_6": reference["p_ge_6"],
                "prepare": reference["p_ge_6"] >= model.DEFAULT_PROB,
                "same_training_rows": reference["training_days"] == result["training_days"],
            }
        return answer


def unavailable(reason):
    return dict(
        status="unavailable", reason=reason, model_version=model.VERSION,
        point_estimate=None, raw_point_estimate=None, probability_method="unavailable",
        probability_high_visits=None, probability_exceed_p75=None, p_ge_5=None, p_ge_6=None,
        comparison_no_weather=None, q10=None, q50=None, q90=None, p10=None, p50=None, p90=None,
        prepare=None, claim_ceiling=DESCRIPTIVE_LIMIT,
    )


def describe(result, decision, replay):
    if result["status"] != "ok":
        return unavailable(result["reason"])
    return dict(
        status="research" if replay else "review_only",
        model_version=result["version"], design=result["design"],
        target=result["target"], lead=result["lead"], delay=result["delay"],
        decision=decision.isoformat(), cutoff=result["cutoff"], training_days=result["training_days"],
        raw_point_estimate=result["mean"], point_estimate=round(result["mean"], 2),
        q10=result["q10"], q50=result["q50"], q90=result["q90"],
        p10=result["q10"], p50=result["q50"], p90=result["q90"],
        comparison_no_weather=None, probability_method="poisson_exact", p_ge_5=result["p_ge_5"], p_ge_6=result["p_ge_6"],
        event_min_visits=model.PRIMARY_EVENT, threshold=model.DEFAULT_PROB,
        # 保留输出兼容字段，但不重用旧 P75、P90 名义或假定的日均量。
        probability_high_visits=100 * result["p_ge_6"], probability_exceed_p75=None,
        prepare=result["p_ge_6"] >= model.DEFAULT_PROB,
        clock="simulation" if replay else "received", claim_ceiling=DESCRIPTIVE_LIMIT,
    )


class ClinicRegistry:
    """服务端核验入口。只保存同一机构、同一地点、同一延迟的一组固定提前期。"""

    def __init__(self, sources, *, point_sha256, delay):
        _require(type(delay) is int and delay in (1, 3) and type(sources) in (list, tuple)
                 and 1 <= len(sources) <= 7, "registry_parameters")
        checked = {}
        for raw, expected_sha256 in sources:
            item = Schedule.checked(raw, expected_sha256, point_sha256)
            _require(not item.replay and item.panel.delay == delay and item.panel.lead not in checked,
                     "unverified_or_mixed_schedules")
            # 同一登记日的可用状态和计数必须跨提前期一致。
            if checked:
                ref = max(checked.values(), key=lambda v: len(v.panel.counts))
                n = min(len(item.panel.counts), len(ref.panel.counts))
                _require(np.array_equal(ref.panel.counts[:n], item.panel.counts[:n], equal_nan=True)
                         and ref.reported_at[:n] == item.reported_at[:n], "registry_mismatch")
            checked[item.panel.lead] = item
        self.schedules = MappingProxyType(checked)
        self.delay = delay
        self.point_sha256 = point_sha256

    def forecast(self, target, lead, *, as_of=None):
        _require(type(lead) is int and 0 <= lead <= 6, "lead")
        item = self.schedules.get(lead)
        if not item or item.replay:
            return unavailable("lead_missing")
        return item.forecast(target, as_of=utcnow() if as_of is None else as_of)


def attach_review_registry(app, snapshots):
    """受控进程启动时由操作方显式提供一组（汇总字节、独立核准的摘要）。不接受网页上传。"""
    from services.clinic_protocol import matches_code

    key = "clinic_projection_v3"
    app.extensions.pop(key, None)
    if app.config.get("CLINIC_PROJECTION_ENABLED") is not True or not matches_code():
        return False
    try:
        registry = ClinicRegistry(
            snapshots, point_sha256=POINT_SHA256, delay=app.config.get("CLINIC_REPORT_DELAY"),
        )
    except (ValueError, TypeError, ArithmeticError, RecursionError):
        app.logger.warning("机构汇总未登记，略过门诊估计。")
        return False
    app.extensions[key] = registry
    return True

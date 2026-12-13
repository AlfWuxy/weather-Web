"""机构 60 岁及以上日人次的开发模型。网页和离线回放共用，模块不读数据库。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
import hashlib
import math

import numpy as np
from scipy.interpolate import CubicSpline
from scipy.stats import poisson

# 定义只对应同一机构的同一口径。换源是记录过程变化，不能由此推断生理效应。
SWITCH = date(2024, 12, 1)
START = date(2024, 4, 1)
WARMUP = 41
MIN_TRAIN = 90
DECISION_HOUR = 7
MIN_SCALE = (0.25, 0.15, 0.20, 0.20)
# 来自建模开始前 487 天日均温，固定后禁止按当期样本重算。
KNOTS = np.array([0.444, 6.81, 13.43, 22.62, 27.722])
KNOTS.flags.writeable = False
_BASIS = CubicSpline(KNOTS, np.eye(len(KNOTS)), bc_type="natural", extrapolate=False)
VERSION = "duchang-60plus/count-v3"
DEFAULT_DESIGN = "source_spline"
PENALTY = 16.0
DEFAULT_PROB = 0.30
PRIMARY_EVENT = 6
SECONDARY_EVENT = 5
DESIGNS = ("calendar", "recent", "source", "pooled_spline", DEFAULT_DESIGN,
           "source_lags", "separate", "separate_spline", "source_lags_wet")


def _check(ok, reason):
    if not ok:
        raise ValueError(reason)


def spline(values):
    """自然样条基，以边界切线向外延长。避免首个冬季被训练范围截平。"""
    v = np.asarray(values, dtype=float)
    _check(np.all(np.isfinite(v)) and np.all((v >= -90) & (v <= 60)), "temperature_range")
    x = np.clip(v, KNOTS[0], KNOTS[-1])
    return _BASIS(x) + (v - x)[..., None] * _BASIS(x, 1)


@dataclass(frozen=True)
class Panel:
    """每行是目标日，以当地 7 时为决策时点。缺记录保持缺失，未报不填零。"""
    start: date
    lead: int
    delay: int
    counts: np.ndarray = field(repr=False)
    visible_from: np.ndarray = field(repr=False)
    blocks: dict = field(repr=False)
    source_start: int

    def target(self, i):
        return self.start + timedelta(days=int(i))

    def matrix(self, design=DEFAULT_DESIGN):
        _check(design in DESIGNS, "unknown_design")
        cols = [self.blocks["calendar"]]
        if design != "calendar":
            cols.append(self.blocks["separate_recent" if design.startswith("separate") else "recent"])
        if design.startswith("source"):
            cols.append(self.blocks["source"])
        if "spline" in design or "lags" in design:
            cols.append(self.blocks["today"])
        if "lags" in design:
            cols.append(self.blocks["past"])
        if design == "source_lags_wet":
            cols.append(self.blocks["rain"])
        return np.column_stack(cols)

    def training(self, i, design, matrix):
        cutoff = i - self.lead - self.delay
        _check(type(i) is int and 0 <= i < len(self.counts), "target_index")
        first = WARMUP
        if design.startswith("separate") and i >= self.source_start:
            first = max(first, self.source_start)
        idx = np.arange(first, cutoff + 1)
        # 已报告的历史结果可以参与以后各轮拟合。历史特征仍按各行当时可见的资料计算。
        good = ((self.visible_from[idx] <= i - self.lead) & np.isfinite(self.counts[idx])
                & np.isfinite(matrix[idx]).all(axis=1))
        return idx[good]


def _numeric(x, shape, lo, hi, reason, missing=False):
    # 先检查原始元素，避免混合列表将布尔值静默转换成整数。
    if not isinstance(x, np.ndarray):
        _check(all(not isinstance(v, (bool, np.bool_)) for v in np.asarray(x, dtype=object).flat), reason)
    v = np.asarray(x)
    _check(v.shape == shape and v.dtype.kind in "fiu", reason)
    v = v.astype(float, copy=True)
    valid = (v >= lo) & (v <= hi)
    _check(np.all(valid | (np.isnan(v) & missing)), reason)
    return v


def prepare(start, counts, daily_temperature, issued, rain, lead, delay, *, report_days=None):
    """从日历、实报日人次和在决策前起报的 15 天温度构建设计矩阵。

    issued 为逐列起报的日序号。前晚 20 时版记为决策日前一日，
    过去日用对应日 H0，未来日取与目标日相同的预报版本。
    """
    _check(type(start) is date and start >= START, "start_date")
    _check(type(lead) is int and 0 <= lead <= 6 and type(delay) is int and delay in (1, 3),
           "issue_offset")
    n = len(counts)
    _check(WARMUP + MIN_TRAIN <= n <= 5000, "calendar_size")
    y = _numeric(counts, (n,), 0, 10000, "count_value", True)
    _check(np.all(np.isnan(y) | (y == np.floor(y))), "fractional_count")
    y.flags.writeable = False
    t = _numeric(daily_temperature, (n, 15), -90, 60, "weather_value", True)
    rain = _numeric(rain, (n,), 0, 3000, "rain_value", True)
    stamps = _numeric(issued, (n, 15), -15, n, "issue_index")
    days = np.arange(n)
    expected = days[:, None] - np.maximum(lead, np.arange(15)) - 1
    _check(np.array_equal(stamps, expected), "wrong_vintage")
    # 报告延迟是最短等待天数。实际晚报时，最早从收齐后的决策时刻开始纳入。
    visible_from = days + delay
    if report_days is not None:
        reported = _numeric(report_days, (n,), 1, date.max.toordinal(), "report_day", True)
        _check(np.array_equal(np.isfinite(reported), np.isfinite(y)), "report_missingness")
        known = np.isfinite(y)
        _check(np.all((reported[known] > days[known]) & (reported[known] == np.floor(reported[known]))),
               "invalid_report_day")
        visible_from[known] = np.maximum(visible_from[known], reported[known].astype(int))
    visible_from[~np.isfinite(y)] = n + delay
    visible_from.flags.writeable = False
    weekday = np.eye(7)[(days + start.weekday()) % 7]
    phi = (days + (start - START).days) * (2 * np.pi / 365.2425)
    change = (SWITCH - start).days
    blocks = {"calendar": np.column_stack((weekday, np.sin(phi), np.cos(phi))),
              "source": (days >= change).astype(float), "rain": np.log1p(rain)}

    def recent(separate):
        end = days[WARMUP:] - lead - delay
        cols = []
        for left, right in ((0, 7), (7, 28)):
            idx = end[:, None] - np.arange(left, right)
            a = y[idx]
            # 此处使用训练行自己的时钟，避免把后来才知道的结果倒灌到当年的近期窗口。
            a[visible_from[idx] > days[WARMUP:, None] - lead] = np.nan
            if separate:
                a[(idx >= change) != (days[WARMUP:, None] >= change)] = np.nan
            known = np.isfinite(a).sum(1)
            mean = np.divide(np.nansum(a, axis=1), known, out=np.full(len(end), np.nan), where=known > 0)
            cols.extend([np.log1p(mean), known / (right - left)])
        packed = np.full((n, 4), np.nan)
        packed[WARMUP:] = np.column_stack([cols[0], cols[2], cols[1], cols[3]])
        return packed

    blocks["recent"] = recent(False)
    blocks["separate_recent"] = recent(True)
    def daily_basis(a):
        out = np.full((n, len(KNOTS)), np.nan)
        mask = np.isfinite(a).all(axis=1)
        if mask.any():
            out[mask] = spline(a[mask]).mean(axis=1)
        return out
    blocks["today"] = daily_basis(t[:, :1])
    blocks["past"] = np.column_stack([daily_basis(t[:, 1:4]), daily_basis(t[:, 4:15])])
    for column in blocks.values():
        column.flags.writeable = False
    return Panel(start, lead, delay, y, visible_from, blocks, change)


def standardize(x, row, design):
    """按自然单位缩放。近期人次设尺度下限，全零列的系数由惩罚收缩到零。"""
    center = x.mean(axis=0)
    scale = np.ones_like(center)
    if design != "calendar":
        scale[9:13] = np.maximum(x[:, 9:13].std(axis=0), MIN_SCALE)
    return (np.column_stack([np.ones(len(x)), (x - center) / scale]),
            np.r_[1.0, (row - center) / scale], center, scale)


def ridge_poisson(x, y, penalty=PENALTY):
    """惩罚泊松对数似然，截距不惩罚。外推异常拒绝输出，绝不把均值硬改成上限。"""
    _check(type(penalty) in (int, float) and math.isfinite(penalty)
           and 0 < penalty <= 1000 and y.mean() > 0, "invalid_fit")
    pen = np.full(x.shape[1], float(penalty))
    pen[0] = 0.
    beta = np.zeros(len(pen))
    beta[0] = math.log(y.mean())
    def objective(b):
        eta = x @ b
        if not np.all(np.abs(eta) < 60):
            return math.inf
        return np.exp(eta).sum() - y @ eta + 0.5 * (pen * b) @ b
    for _ in range(60):
        mu = np.exp(x @ beta)
        grad = x.T @ (mu - y) + pen * beta
        if np.max(np.abs(grad)) < 1e-7:
            return beta
        hessian = (x.T * mu) @ x
        hessian.flat[::len(beta) + 1] += pen
        step = np.linalg.solve(hessian, grad)
        current = objective(beta)
        for i in range(30):
            alpha = 2. ** -i
            following = beta - alpha * step
            if objective(following) <= current - 1e-4 * alpha * (grad @ step) + 1e-12 * (1 + abs(current)):
                beta = following
                break
        else:
            break
    raise ValueError("fit_not_converged")


def projection(panel, i, design=DEFAULT_DESIGN, *, penalty=PENALTY, matrix=None):
    """固定提前期，每个目标日只估计一次。绝不以人次标签充当就诊者人数。"""
    _check(isinstance(panel, Panel) and design in DESIGNS and type(i) is int, "projection_input")
    x = panel.matrix(design) if matrix is None else matrix
    idx = panel.training(i, design, x)
    cutoff = i - panel.lead - panel.delay
    record = dict(version=VERSION, design=design, lead=panel.lead, delay=panel.delay,
                  target=panel.target(i).isoformat(), cutoff=panel.target(cutoff).isoformat(),
                  training_days=int(len(idx)), status="unavailable")
    if not np.isfinite(x[i]).all():
        return dict(record, reason="recent_or_weather_gap")
    if len(idx) < MIN_TRAIN:
        return dict(record, reason="history_short")
    if not np.any(panel.counts[idx] > 0):
        return dict(record, reason="no_positive_training_count")
    xx, z, center, scale = standardize(x[idx], x[i], design)
    try:
        betas = ridge_poisson(xx, panel.counts[idx], penalty)
    except np.linalg.LinAlgError:
        return dict(record, reason="fit_not_converged")
    except ValueError as exc:
        if str(exc) != "fit_not_converged":
            raise
        return dict(record, reason="fit_not_converged")
    log_mu = float(z @ betas)
    if not math.isfinite(log_mu) or not -25 < log_mu < math.log(10000):
        return dict(record, reason="outside_numeric_support")
    mu = math.exp(log_mu)
    stamp = hashlib.sha256(np.r_[center, scale, betas, penalty].astype("<f8").tobytes()).hexdigest()
    p5, p6 = poisson.sf([SECONDARY_EVENT - 1, PRIMARY_EVENT - 1], mu)
    q10, q50, q90 = poisson.ppf([0.10, 0.50, 0.90], mu)
    return dict(record, status="ok", coefficient_sha256=stamp, mean=mu,
                p_ge_5=float(p5), p_ge_6=float(p6), q10=int(q10), q50=int(q50), q90=int(q90))

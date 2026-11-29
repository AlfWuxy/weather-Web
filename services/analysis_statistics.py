"""暴露与预警研究共用的统计计算。输入序列和样本阈值由研究入口确定。"""
import math
from collections.abc import Sequence
from typing import TypedDict


class ProbabilityObservation(TypedDict):
    probability: float
    observed: int


def brier_score_from_pairs(pairs: Sequence[ProbabilityObservation]) -> float | None:
    """按每条可核验预警等权计算概率误差，空样本没有分数。"""
    if not pairs:
        return None
    return sum((row['probability'] - row['observed']) ** 2 for row in pairs) / len(pairs)


def pearson_corr(x_values, y_values):
    """计算皮尔逊相关系数"""
    if not x_values or not y_values or len(x_values) != len(y_values) or len(x_values) < 2:
        return None
    x_mean = sum(x_values) / len(x_values)
    y_mean = sum(y_values) / len(y_values)
    num = sum((x - x_mean) * (y - y_mean) for x, y in zip(x_values, y_values))
    den_x = math.sqrt(sum((x - x_mean) ** 2 for x in x_values))
    den_y = math.sqrt(sum((y - y_mean) ** 2 for y in y_values))
    if den_x == 0 or den_y == 0:
        return None
    return num / (den_x * den_y)


def percentile(values, q, *, leading_zeros=0):
    """有序样本的线性插值，可将开头连续的零隐式保存。"""
    size = len(values) + leading_zeros
    if not size:
        return None

    def value_at(index):
        return 0 if index < leading_zeros else values[index - leading_zeros]

    position = (size - 1) * q
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return value_at(low)
    weight = position - low
    return value_at(low) * (1 - weight) + value_at(high) * weight


def gini(values):
    """Gini coefficient for non-negative values."""
    valid = sorted(
        float(value) for value in values
        if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0
    )
    count = len(valid)
    if count == 0:
        return None
    total = sum(valid)
    if total <= 0:
        return 0.0
    weighted_sum = 0.0
    for idx, value in enumerate(valid, start=1):
        weighted_sum += idx * value
    gini = (2 * weighted_sum) / (count * total) - (count + 1) / count
    return max(0.0, min(1.0, gini))


def roc_auc_from_pairs(pairs):
    """基于概率-观测对计算二分类 ROC AUC（Mann-Whitney 近似）。"""
    valid = []
    for item in pairs or []:
        try:
            prob = float(item.get('probability'))
            obs = int(item.get('observed'))
        except (TypeError, ValueError, AttributeError):
            continue
        if not (0.0 <= prob <= 1.0):
            continue
        if obs not in (0, 1):
            continue
        valid.append((prob, obs))
    if len(valid) < 2:
        return None

    pos_scores = [score for score, obs in valid if obs == 1]
    neg_scores = [score for score, obs in valid if obs == 0]
    n_pos = len(pos_scores)
    n_neg = len(neg_scores)
    if n_pos == 0 or n_neg == 0:
        return None

    wins = 0.0
    ties = 0.0
    for pos in pos_scores:
        for neg in neg_scores:
            if pos > neg:
                wins += 1.0
            elif pos == neg:
                ties += 1.0
    auc = (wins + 0.5 * ties) / (n_pos * n_neg)
    return max(0.0, min(1.0, auc))


def build_quantile_bins(values, bucket_count, fallback_bins):
    valid = sorted(
        value for value in values
        if isinstance(value, (int, float)) and math.isfinite(value)
    )
    if len(valid) < bucket_count * 3:
        return fallback_bins

    edges = []
    for idx in range(bucket_count + 1):
        edge = percentile(valid, idx / bucket_count)
        if edge is None:
            return fallback_bins
        edges.append(round(edge, 2))

    normalized = [edges[0]]
    for edge in edges[1:]:
        if edge <= normalized[-1]:
            edge = round(normalized[-1] + 0.1, 2)
        normalized.append(edge)

    if len(normalized) != len(fallback_bins):
        return fallback_bins
    return normalized


def rr_with_ci(observed, expected):
    if expected is None or expected <= 0:
        return None, None, None
    if observed <= 0:
        # Poisson 95% upper bound when observed=0 is approximately 3.0.
        return 0.0, 0.0, 3.0 / expected

    rr = observed / expected
    se = 1.0 / math.sqrt(observed)
    ci_low = math.exp(math.log(rr) - 1.96 * se)
    ci_high = math.exp(math.log(rr) + 1.96 * se)
    return rr, ci_low, ci_high


def corr_with_ci(xs, ys):
    """Pearson correlation with Fisher-z 95% CI."""
    n = len(xs)
    if n < 2 or n != len(ys):
        return None, None, None

    corr = pearson_corr(xs, ys)
    if corr is None or not math.isfinite(corr):
        return None, None, None

    bounded = max(-0.999999, min(0.999999, corr))
    if n <= 3:
        return bounded, None, None

    z = 0.5 * math.log((1 + bounded) / (1 - bounded))
    se = 1.0 / math.sqrt(max(1, n - 3))
    z_low = z - 1.96 * se
    z_high = z + 1.96 * se
    corr_low = math.tanh(z_low)
    corr_high = math.tanh(z_high)
    return bounded, corr_low, corr_high

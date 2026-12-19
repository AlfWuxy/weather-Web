"""按同一批社区的窗口病例、人口与坐标计算历史负担和空间热点。"""
import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class CommunityHistory:
    by_community: dict[str, dict]
    window_days: int
    baseline_rate_per_person_day: float | None
    median_uncertainty_index: float | None
    hotspot_counts: dict[str, int]

    @property
    def available(self):
        return self.baseline_rate_per_person_day is not None


def percentile_ranks(values_by_community):
    """计算 0–100 分位，并列值取所占区间中点。"""
    values = np.array(list(values_by_community.values()), dtype=float)
    ranks = {}
    for name, value in values_by_community.items():
        value = float(value)
        below = np.count_nonzero(values < value)
        equal = np.count_nonzero(values == value)
        ranks[name] = float((below + 0.5 * equal) / values.size * 100)
    return ranks


def _relative_risk(observed: int, expected: float | None) -> tuple[float | None, float | None, float | None, float]:
    """返回 O/E、Byar 近似 Poisson 95% 区间与 P(O/E>1)。"""
    if expected is None or expected <= 0:
        return None, None, None, 0.5
    if observed <= 0:
        # 基于 Gamma(1,1) 弱先验的零观测后验概率 P(theta > 1 | O=0, E) = exp(-E)，限制在 <=0.5。
        return 0.0, 0.0, 3.0 / expected, min(0.5, math.exp(-expected))

    rr = observed / expected
    o_low = observed * (1.0 - 1.0 / (9.0 * observed) - 1.96 / (3.0 * math.sqrt(observed))) ** 3
    o_high = (observed + 1.0) * (1.0 - 1.0 / (9.0 * (observed + 1.0)) + 1.96 / (3.0 * math.sqrt(observed + 1.0))) ** 3
    ci_low = max(0.0, o_low) / expected
    ci_high = o_high / expected
    log_rr = math.log(max(rr, 1e-9))
    se = 1.0 / math.sqrt(observed)
    probability = 0.5 * (1.0 + math.erf((log_rr / se) / math.sqrt(2.0)))
    return rr, ci_low, ci_high, probability


def _rounded(value: float | None, digits: int = 3) -> float | None:
    return round(value, digits) if value is not None else None


def _estimate_eb_prior_variance(
    observed: dict[str, int],
    expected: dict[str, float],
    global_sir: float | None,
) -> float | None:
    """按 Marshall / Clayton-Kaldor 矩估计计算村间真实先验方差 s²。"""
    if global_sir is None or global_sir <= 0:
        return None
    pairs = [(observed[name], exp) for name, exp in expected.items() if exp > 0 and name in observed]
    if not pairs:
        return None
    sum_e = sum(exp for _, exp in pairs)
    mean_e = sum_e / len(pairs)
    weighted_var = sum(exp * ((obs / exp) - global_sir) ** 2 for obs, exp in pairs) / sum_e
    raw_s2 = max(0.0, weighted_var - global_sir / mean_e)
    # 设弱先验下界，避免小批量均质数据把所有社区完全坍缩到 global_sir。
    return max(raw_s2, global_sir / 12.0)


def _case_statistics(
    observed: int | None,
    expected: float | None,
    global_sir: float | None,
    prior_variance: float | None,
) -> dict:
    rr = ci_low = ci_high = smoothed_sir = probability = uncertainty = None
    certainty = 'unavailable'
    if observed is not None:
        rr, ci_low, ci_high, probability = _relative_risk(observed, expected)
        if rr is not None and expected is not None and expected > 0 and global_sir is not None:
            if prior_variance is not None and prior_variance > 0:
                weight = prior_variance / (prior_variance + global_sir / expected)
            else:
                weight = expected / (expected + 8.0)
            smoothed_sir = weight * rr + (1.0 - weight) * global_sir

        if expected is None or expected < 3:
            certainty, offset = 'low', 20.0
        elif expected < 8:
            certainty, offset = 'medium', 8.0
        else:
            certainty, offset = 'high', 0.0
        ci_width = ci_high - ci_low if ci_low is not None and ci_high is not None else 3.0
        uncertainty = min(100.0, ci_width * 30.0 + offset)

    return {
        'historical_component_available': observed is not None,
        'observed_cases': observed,
        'expected_cases': _rounded(expected),
        'sir': _rounded(rr),
        'ci_low': _rounded(ci_low),
        'ci_high': _rounded(ci_high),
        'smoothed_sir': _rounded(smoothed_sir),
        'probability_exceed_baseline': _rounded(probability, 4),
        'certainty': certainty,
        'uncertainty_index': _rounded(uncertainty, 1),
    }


def _distance_m(coord_a: tuple[float, float], coord_b: tuple[float, float]) -> float:
    """从两点的弧度坐标计算球面距离。"""
    lon1, lat1 = coord_a
    lon2, lat2 = coord_b
    haversine = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(haversine)))


def _benjamini_hochberg_q(p_values: np.ndarray) -> np.ndarray:
    """计算 Benjamini-Hochberg FDR 校正后的 q 值。"""
    n = p_values.size
    if n == 0:
        return np.array([], dtype=float)
    order = np.argsort(p_values)
    ranked = p_values[order] * (n / np.arange(1, n + 1, dtype=float))
    adjusted = np.minimum.accumulate(ranked[::-1])[::-1]
    q_values = np.empty(n, dtype=float)
    q_values[order] = np.clip(adjusted, 0.0, 1.0)
    return q_values


def _hotspot_category(z_score: float, q_value: float) -> str:
    if q_value <= 0.01:
        if z_score > 0:
            return '热点(99%)'
        if z_score < 0:
            return '冷点(99%)'
    if q_value <= 0.05:
        if z_score > 0:
            return '热点(95%)'
        if z_score < 0:
            return '冷点(95%)'
    return '无显著'


def _add_hotspots(
    coordinates: dict[str, tuple[float | None, float | None]],
    metrics: dict[str, dict],
    burden_values: dict[str, float],
) -> None:
    points: dict[str, tuple[float, float]] = {}
    for name, (lon, lat) in coordinates.items():
        row = metrics[name]
        row.update(
            hotspot_z=None,
            hotspot_p=None,
            hotspot_q=None,
            hotspot_category='样本不足' if row['historical_component_available'] else '数据不足',
        )
        if name in burden_values and lon is not None and lat is not None:
            points[name] = (lon, lat)

    n = len(points)
    if n < 3:
        return
    values = np.array([burden_values[name] for name in points], dtype=float)
    std = float(np.std(values))
    if std <= 1e-9:
        for name in points:
            metrics[name].update(hotspot_z=0.0, hotspot_p=1.0, hotspot_q=1.0, hotspot_category='无显著')
        return

    # 以最近邻距离的中位数定半径。按行算距离，避免保存社区数平方大小的矩阵。
    coords = [(math.radians(float(lon)), math.radians(float(lat))) for lon, lat in points.values()]
    nearest_indices = []
    nearest_distances = []
    for i, coord in enumerate(coords):
        distances = [_distance_m(coord, other) for other in coords]
        nearest = min((j for j in range(n) if j != i), key=distances.__getitem__)
        nearest_indices.append(nearest)
        nearest_distances.append(distances[nearest])
    radius = max(300.0, min(float(np.median(nearest_distances) * 1.6), 5000.0))

    mean = float(np.mean(values))
    names = list(points)
    z_scores: list[float] = []
    p_values: list[float] = []
    for i in range(n):
        weights = [1.0 if _distance_m(coords[i], other) <= radius else 0.0 for other in coords]
        weights[i] = 1.0
        if sum(weights) <= 1.0:
            # 孤点连接最近邻，距离相等时沿用档案输入顺序。
            weights[nearest_indices[i]] = 1.0
        sum_w = float(sum(weights))
        # 二值权重满足 Σw² = Σw。
        denom_term = (n * sum_w - sum_w ** 2) / (n - 1)
        denom = std * math.sqrt(max(denom_term, 0.0))
        numerator = float(np.dot(weights, values) - mean * sum_w)
        z_score = numerator / denom if denom > 1e-9 else 0.0
        p_value = math.erfc(abs(z_score) / math.sqrt(2.0))
        z_scores.append(z_score)
        p_values.append(p_value)

    q_values = _benjamini_hochberg_q(np.array(p_values, dtype=float))
    for name, z_score, p_value, q_value in zip(names, z_scores, p_values, q_values.tolist(), strict=True):
        metrics[name].update(
            hotspot_z=round(z_score, 3),
            hotspot_p=round(p_value, 4),
            hotspot_q=round(q_value, 4),
            hotspot_category=_hotspot_category(z_score, q_value),
        )


def calculate_community_history(communities, counts_by_community, *, matched_records, window_days):
    """输入已按权限筛选的唯一社区行和同一窗口的匹配计数，返回独立的新结果。

    负担分位与热点都取三位小数的平滑 O/E。分位自身保留全精度供综合风险加权。
    """
    days = max(1, int(window_days))
    matched = int(matched_records)
    populations: dict[str, float] = {}
    coordinates: dict[str, tuple[float | None, float | None]] = {}
    for row in communities:
        name = row['community']
        populations[name] = max(float(row.get('population') or 0.0), 0.0)
        coordinates[name] = (row.get('longitude'), row.get('latitude'))
    total_population = sum(populations.values())
    baseline: float | None = None
    global_sir: float | None = None
    observed: dict[str, int] = {}
    expected: dict[str, float] = {}
    if matched > 0 and total_population > 0:
        baseline = matched / (total_population * days)
        expected_sum = 0.0
        for name, population in populations.items():
            observed[name] = int(counts_by_community.get(name, 0))
            if population > 0:
                expected[name] = baseline * population * days
                expected_sum += expected[name]
        if expected_sum > 0:
            global_sir = sum(observed.values()) / expected_sum

    prior_variance = _estimate_eb_prior_variance(observed, expected, global_sir)
    metrics = {
        name: _case_statistics(observed.get(name), expected.get(name), global_sir, prior_variance)
        for name in populations
    }
    burden_values: dict[str, float] = {}
    for name, row in metrics.items():
        burden = row['smoothed_sir'] if row['smoothed_sir'] is not None else row['sir']
        if burden is not None:
            burden_values[name] = burden
    ranks = percentile_ranks(burden_values)
    for name, row in metrics.items():
        # 整批可用而单个社区缺少分母时，保留中性负担分位。
        row['burden_percentile'] = ranks.get(name, 50.0) if baseline is not None else None
    _add_hotspots(coordinates, metrics, burden_values)

    hotspot_counts = dict.fromkeys(
        ('热点(99%)', '热点(95%)', '冷点(99%)', '冷点(95%)', '无显著', '样本不足'), 0
    )
    uncertainties: list[float] = []
    for row in metrics.values():
        label = row['hotspot_category']
        hotspot_counts[label] = hotspot_counts.get(label, 0) + 1
        if row['uncertainty_index'] is not None:
            uncertainties.append(row['uncertainty_index'])
    median = round(float(np.median(uncertainties)), 1) if uncertainties else None
    return CommunityHistory(
        by_community=metrics,
        window_days=days,
        baseline_rate_per_person_day=baseline,
        median_uncertainty_index=median,
        hotspot_counts=hotspot_counts,
    )

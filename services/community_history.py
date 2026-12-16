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


def _relative_risk(observed, expected):
    """返回 O/E、近似 Poisson 95% 区间与 P(O/E>1)。"""
    if expected is None or expected <= 0:
        return None, None, None, 0.5
    if observed <= 0:
        return 0.0, 0.0, 3.0 / expected, 0.05

    rr = observed / expected
    log_rr = math.log(max(rr, 1e-9))
    se = 1.0 / math.sqrt(observed)
    ci_low = math.exp(log_rr - 1.96 * se)
    ci_high = math.exp(log_rr + 1.96 * se)
    probability = 0.5 * (1.0 + math.erf((log_rr / se) / math.sqrt(2.0)))
    return rr, ci_low, ci_high, probability


def _rounded(value, digits=3):
    return round(value, digits) if value is not None else None


def _case_statistics(observed, expected, global_sir):
    rr = ci_low = ci_high = smoothed_sir = probability = uncertainty = None
    certainty = 'unavailable'
    if observed is not None:
        rr, ci_low, ci_high, probability = _relative_risk(observed, expected)
        if rr is not None:
            weight = expected / (expected + 8.0)
            smoothed_sir = weight * rr + (1.0 - weight) * global_sir

        if expected is None or expected < 3:
            certainty, offset = 'low', 20.0
        elif expected < 8:
            certainty, offset = 'medium', 8.0
        else:
            certainty, offset = 'high', 0.0
        ci_width = ci_high - ci_low if ci_low is not None else 3.0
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


def _distance_m(coord_a, coord_b):
    """从两点的弧度坐标计算球面距离。"""
    lon1, lat1 = coord_a
    lon2, lat2 = coord_b
    haversine = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371000 * math.asin(math.sqrt(haversine))


def _hotspot_category(z_score):
    if z_score >= 2.58:
        return '热点(99%)'
    if z_score >= 1.96:
        return '热点(95%)'
    if z_score <= -2.58:
        return '冷点(99%)'
    if z_score <= -1.96:
        return '冷点(95%)'
    return '无显著'


def _add_hotspots(coordinates, metrics, burden_values):
    points = {}
    for name, (lon, lat) in coordinates.items():
        row = metrics[name]
        row.update(
            hotspot_z=None,
            hotspot_p=None,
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
            metrics[name].update(hotspot_z=0.0, hotspot_p=1.0, hotspot_category='无显著')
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
    for i, name in enumerate(points):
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
        metrics[name].update(
            hotspot_z=round(z_score, 3),
            hotspot_p=round(p_value, 4),
            hotspot_category=_hotspot_category(z_score),
        )


def calculate_community_history(communities, counts_by_community, *, matched_records, window_days):
    """输入已按权限筛选的唯一社区行和同一窗口的匹配计数，返回独立的新结果。

    负担分位与热点都取三位小数的平滑 O/E。分位自身保留全精度供综合风险加权。
    """
    days = max(1, int(window_days))
    matched = int(matched_records)
    populations = {}
    coordinates = {}
    for row in communities:
        name = row['community']
        populations[name] = max(float(row.get('population') or 0.0), 0.0)
        coordinates[name] = (row.get('longitude'), row.get('latitude'))
    total_population = sum(populations.values())
    baseline = global_sir = None
    observed = {}
    expected = {}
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

    metrics = {
        name: _case_statistics(observed.get(name), expected.get(name), global_sir)
        for name in populations
    }
    burden_values = {}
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
    uncertainties = []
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

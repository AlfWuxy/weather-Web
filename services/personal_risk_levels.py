"""个人融合评估的分数区间、风险分档和行动优先级。"""
from bisect import bisect_right
import math
from statistics import pstdev
from typing import TypedDict


_MEDIUM_RISK_MIN = 40.0
_HIGH_RISK_MIN = 70.0
_MATRIX_THRESHOLDS = (25.0, 50.0, 75.0)
_MATRIX_LEVELS = ('low', 'medium', 'high', 'very_high')


class PersonalRiskLevels(TypedDict):
    risk_score: float
    risk_level: str
    risk_interval: dict[str, float | str]
    risk_probabilities: dict[str, float]
    high_risk_probability: float
    cap_semantics: dict[str, str]
    impact_likelihood: dict[str, int | float | str]


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def _risk_probabilities(mean_score: float, spread: float) -> dict[str, float]:
    sigma = max(6.0, spread + 5.0)

    def cdf(x: float) -> float:
        z = (x - mean_score) / (sigma * math.sqrt(2.0))
        return 0.5 * (1.0 + math.erf(z))

    low = _clamp(cdf(_MEDIUM_RISK_MIN), 0.0, 1.0)
    high = _clamp(1.0 - cdf(_HIGH_RISK_MIN), 0.0, 1.0)
    medium = _clamp(1.0 - low - high, 0.0, 1.0)
    total = low + medium + high
    if total <= 0:
        return {'low': 0.33, 'medium': 0.34, 'high': 0.33}
    return {'low': low / total, 'medium': medium / total, 'high': high / total}


def _cap_semantics(score: float, high_probability: float, uncertainty_label: str) -> dict[str, str]:
    if score >= 85:
        severity = 'extreme'
    elif score >= 70:
        severity = 'severe'
    elif score >= 50:
        severity = 'moderate'
    else:
        severity = 'minor'

    if high_probability >= 0.7:
        certainty = 'likely'
    elif high_probability >= 0.45:
        certainty = 'possible'
    else:
        certainty = 'unlikely'

    # 紧急度沿用原始确定性。高不确定性仅降低最终输出和矩阵使用的确定性。
    if severity in ('extreme', 'severe') and certainty == 'likely':
        urgency = 'immediate'
    elif severity in ('severe', 'moderate'):
        urgency = 'expected'
    else:
        urgency = 'future'
    if uncertainty_label == '高' and certainty == 'likely':
        certainty = 'possible'

    return {'severity': severity, 'certainty': certainty, 'urgency': urgency}


def _impact_likelihood(
    fused_score: float, screening_score: float, high_probability: float, certainty: str,
) -> dict[str, int | float | str]:
    impact_score = _clamp(0.7 * fused_score + 0.3 * screening_score, 0.0, 100.0)
    raw_likelihood = _clamp(high_probability * 100.0, 0.0, 100.0)
    adjustment = {'likely': 8.0, 'unlikely': -8.0}.get(certainty, 0.0)
    likelihood_score = _clamp(raw_likelihood + adjustment, 0.0, 100.0)
    impact_index = bisect_right(_MATRIX_THRESHOLDS, impact_score)
    likelihood_index = bisect_right(_MATRIX_THRESHOLDS, likelihood_score)
    return {
        'impact_bucket': _MATRIX_LEVELS[impact_index],
        'likelihood_bucket': _MATRIX_LEVELS[likelihood_index],
        'matrix_score': (impact_index + 1) * (likelihood_index + 1),
        'impact_score': round(impact_score, 1),
        'likelihood_raw_score': round(raw_likelihood, 1),
        'certainty_adjustment': adjustment,
        'likelihood_score': round(likelihood_score, 1),
    }


def personal_risk_levels(
    fused_score: float, path_scores: tuple[float, float, float], screening_score: float,
) -> PersonalRiskLevels:
    """以未舍入的分值分档。仅 A/B/C 三条路径参与离散度计算。"""
    spread = max(pstdev(path_scores), 4.0)
    interval_half = _clamp(spread * 1.45, 6.0, 22.0)
    uncertainty_label = ('低', '中', '高')[bisect_right((6.0, 11.0), spread)]
    probabilities = _risk_probabilities(fused_score, spread)
    high_probability = probabilities['high']
    cap = _cap_semantics(fused_score, high_probability, uncertainty_label)
    risk_index = bisect_right((_MEDIUM_RISK_MIN, _HIGH_RISK_MIN), fused_score)
    return {
        'risk_score': round(fused_score, 1),
        'risk_level': ('低风险', '中风险', '高风险')[risk_index],
        'risk_interval': {
            'low': round(_clamp(fused_score - interval_half, 0.0, 100.0), 1),
            'high': round(_clamp(fused_score + interval_half, 0.0, 100.0), 1),
            'spread': round(spread, 2),
            'label': uncertainty_label,
        },
        'risk_probabilities': {level: round(value, 4) for level, value in probabilities.items()},
        'high_risk_probability': round(high_probability, 4),
        'cap_semantics': cap,
        'impact_likelihood': _impact_likelihood(fused_score, screening_score, high_probability, cap['certainty']),
    }

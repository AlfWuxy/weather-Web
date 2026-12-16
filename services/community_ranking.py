"""同一授权范围内的社区综合排名、影响矩阵与公平性分层。"""
from dataclasses import dataclass

import numpy as np

from services.community_history import CommunityHistory, percentile_ranks


@dataclass(frozen=True)
class CommunityRanking:
    rows: list[dict]
    matrix: dict
    heatrisk_counts: dict[str, int]
    equity: dict


_LEVELS = ('low', 'medium', 'high', 'very_high')


def impact_likelihood_matrix(rows: list[dict]) -> dict:
    """无社区时返回空计数，缺少病例历史时保留全部零计数格。"""
    counts = {x: {y: 0 for y in _LEVELS} for x in _LEVELS} if rows else {}
    for row in rows:
        if row['likelihood_bucket'] is not None:
            counts[row['impact_bucket']][row['likelihood_bucket']] += 1
    return {'impact_levels': list(_LEVELS), 'likelihood_levels': list(_LEVELS), 'counts': counts}


def _to_four_level_bucket(score_value):
    """把0-100连续分数映射到 low/medium/high/very_high。"""
    score_value = float(np.clip(score_value, 0.0, 100.0))
    if score_value >= 75:
        return 'very_high'
    if score_value >= 55:
        return 'high'
    if score_value >= 35:
        return 'medium'
    return 'low'

def _heatrisk_level_from_index(risk_index):
    """把项目综合风险指数映射为 0-4 档位。"""
    risk_index = float(np.clip(risk_index, 0.0, 100.0))
    if risk_index >= 80:
        level = 4
        label = '极高'
        color = '#7f1d1d'
    elif risk_index >= 60:
        level = 3
        label = '高'
        color = '#dc2626'
    elif risk_index >= 40:
        level = 2
        label = '中等'
        color = '#f59e0b'
    elif risk_index >= 20:
        level = 1
        label = '轻微'
        color = '#84cc16'
    else:
        level = 0
        label = '最小'
        color = '#16a34a'
    return level, label, color


def _equity_summary(rankings):
    strata_map: dict[str, list[dict]] = {'Q1': [], 'Q2': [], 'Q3': [], 'Q4': []}
    for row in rankings:
        svi = float(row.get('svi_percentile') or 0.0)
        if svi >= 75:
            stratum = 'Q4'
        elif svi >= 50:
            stratum = 'Q3'
        elif svi >= 25:
            stratum = 'Q2'
        else:
            stratum = 'Q1'
        row['equity_stratum'] = stratum
        strata_map[stratum].append(row)

    quartile_defs = [
        ('Q4', '最高脆弱'),
        ('Q3', '较高脆弱'),
        ('Q2', '中等脆弱'),
        ('Q1', '较低脆弱')
    ]
    quartile_rows = []
    for key, label in quartile_defs:
        rows = strata_map.get(key, [])
        if rows:
            avg_risk_index = float(np.mean([float(r.get('risk_index') or 0.0) for r in rows]))
            uncertainty_items = [
                float(r['uncertainty_index'])
                for r in rows if r.get('uncertainty_index') is not None
            ]
            avg_uncertainty = (
                float(np.mean(uncertainty_items)) if uncertainty_items else None
            )
            high_heatrisk = sum(1 for r in rows if int(r.get('heatrisk_level') or 0) >= 3)
        else:
            avg_risk_index = 0.0
            avg_uncertainty = None
            high_heatrisk = 0
        quartile_rows.append({
            'stratum': key,
            'label': label,
            'count': len(rows),
            'avg_risk_index': round(avg_risk_index, 1),
            'avg_uncertainty': round(avg_uncertainty, 1) if avg_uncertainty is not None else None,
            'high_heatrisk_count': high_heatrisk
        })

    priority_candidates = [
        row for row in rankings
        if float(row.get('svi_percentile') or 0.0) >= 75.0
        and (
            float(row.get('risk_index') or 0.0) >= 60.0
            or int(row.get('heatrisk_level') or 0) >= 3
        )
    ]
    if not priority_candidates:
        priority_candidates = sorted(
            rankings,
            key=lambda row: (
                float(row.get('svi_percentile') or 0.0) * 0.55
                + float(row.get('risk_index') or 0.0) * 0.45
            ),
            reverse=True
        )[:5]

    priority_rows = []
    for row in priority_candidates[:8]:
        if int(row.get('heatrisk_level') or 0) >= 3:
            action = '优先安排巡访与高风险人群随访，必要时增加临时接诊能力。'
        elif float(row.get('uncertainty_index') or 0.0) >= 70:
            action = '优先补全数据与病例核验，避免高脆弱社区因样本不足低估风险。'
        else:
            action = '优先开展健康宣教与分层干预，提前准备防暑/防寒资源。'
        priority_rows.append({
            'community': row.get('community'),
            'equity_stratum': row.get('equity_stratum', 'Q4'),
            'svi_percentile': round(float(row.get('svi_percentile') or 0.0), 1),
            'risk_index': round(float(row.get('risk_index') or 0.0), 1),
            'heatrisk_level': int(row.get('heatrisk_level') or 0),
            'uncertainty_index': round(float(row.get('uncertainty_index') or 0.0), 1),
            'recommended_action': action
        })
    return {'quartiles': quartile_rows, 'priority_communities': priority_rows}


def _theme_percentiles(community_risks):
    sensitivity_raw = {}
    exposure_raw = {}
    adaptive_gap_raw = {}
    for item in community_risks:
        name = item['community']
        elderly = float(item.get('elderly_ratio') or 0.0)
        chronic = float(item.get('chronic_disease_ratio') or 0.0)
        heat_island = float(item.get('heat_island_index') or 0.0)
        green_space = float(item.get('green_space_ratio') or 0.0)
        medical_access = float(item.get('medical_accessibility') or 0.0)
        sensitivity_raw[name] = 0.6 * elderly + 0.4 * chronic
        exposure_raw[name] = heat_island
        adaptive_gap_raw[name] = 0.5 * (1.0 - green_space) + 0.5 * (1.0 - medical_access)

    return percentile_ranks(sensitivity_raw), percentile_ranks(exposure_raw), percentile_ranks(adaptive_gap_raw)


def rank_communities(scores: list[dict], history: CommunityHistory) -> CommunityRanking:
    """使用已筛选的评分和同范围历史统计，保留原行及历史分位的精度和内容。"""
    community_risks = [dict(row) for row in scores]
    risk_scores = np.array([float(item.get('risk_score', 0.0)) for item in community_risks], dtype=float)
    mean_score = float(np.mean(risk_scores)) if risk_scores.size else 0.0
    raw_percentiles = percentile_ranks({
        item['community']: float(item.get('risk_score', 0.0))
        for item in community_risks
    })
    for item in community_risks:
        score = float(item.get('risk_score', 0.0))
        item['relative_index'] = round((score / mean_score * 100.0), 1) if mean_score > 0 else 100.0
        item['percentile_rank'] = round(raw_percentiles.get(item['community'], 0.0), 1)

    sensitivity_pct, exposure_pct, adaptive_gap_pct = _theme_percentiles(community_risks)
    level_rank = {level: i for i, level in enumerate(_LEVELS, 1)}
    # 风险等级按未舍入指数判定。展示和稳定排序继续使用一位小数。
    for item in community_risks:
        name = item['community']
        item.update(history.by_community[name])
        svi_percentile = (
            0.40 * sensitivity_pct.get(name, 0.0)
            + 0.25 * exposure_pct.get(name, 0.0)
            + 0.35 * adaptive_gap_pct.get(name, 0.0)
        )
        hazard_pct = float(item.get('normalized_score') or 0.0)
        burden = item['burden_percentile']
        if history.available:
            risk_weights = {'weather': 0.45, 'svi': 0.35, 'burden': 0.20}
            uncertainty_penalty = (
                0.93 if float(item.get('uncertainty_index') or 0.0) >= 70 else 1.0
            )
        else:
            # 历史分量缺失时，把可用权重 0.45/0.35 重新归一化到总和 1。
            risk_weights = {'weather': 0.5625, 'svi': 0.4375, 'burden': 0.0}
            uncertainty_penalty = 1.0

        weather_contribution = risk_weights['weather'] * hazard_pct
        svi_contribution = risk_weights['svi'] * svi_percentile
        burden_contribution = risk_weights['burden'] * (burden or 0.0)
        pre_penalty_total = weather_contribution + svi_contribution + burden_contribution
        risk_index = pre_penalty_total * uncertainty_penalty
        risk_index = float(np.clip(risk_index, 0.0, 100.0))

        heatrisk_level, heatrisk_label, heatrisk_color = _heatrisk_level_from_index(risk_index)

        impact_score = min(
            100.0,
            risk_index * 0.75 + float(item.get('expected_excess_visits') or 0.0) * 6.0
        )
        impact_bucket = _to_four_level_bucket(impact_score)
        if history.available:
            likelihood_score = float(item['probability_exceed_baseline']) * 100.0
            if item.get('certainty') == 'high':
                likelihood_score += 10.0
            elif item.get('certainty') == 'low':
                likelihood_score -= 10.0
            likelihood_score = float(np.clip(likelihood_score, 0.0, 100.0))
            likelihood_bucket = _to_four_level_bucket(likelihood_score)
            matrix_score = level_rank[impact_bucket] * level_rank[likelihood_bucket]
        else:
            likelihood_bucket = None
            matrix_score = None

        item['svi_percentile'] = round(svi_percentile, 1)
        item['theme_scores'] = {
            'sensitivity': round(sensitivity_pct.get(name, 0.0), 1),
            'exposure': round(exposure_pct.get(name, 0.0), 1),
            'adaptive_gap': round(adaptive_gap_pct.get(name, 0.0), 1)
        }
        item['burden_percentile'] = round(float(burden), 1) if burden is not None else None
        item['weather_hazard_score'] = round(hazard_pct, 1)
        item['uncertainty_penalty'] = uncertainty_penalty
        item['risk_weights'] = risk_weights
        item['risk_contributions'] = {
            'weather': round(weather_contribution, 2),
            'svi': round(svi_contribution, 2),
            'burden': round(burden_contribution, 2),
            'before_penalty': round(pre_penalty_total, 2),
            'after_penalty': round(risk_index, 2),
        }
        item['risk_index'] = round(risk_index, 1)
        item['heatrisk_level'] = heatrisk_level
        item['heatrisk_label'] = heatrisk_label
        item['heatrisk_color'] = heatrisk_color
        item['impact_bucket'] = impact_bucket
        item['likelihood_bucket'] = likelihood_bucket
        item['matrix_score'] = matrix_score

    rankings = sorted(
        community_risks,
        key=lambda row: float(row.get('risk_index') or row.get('normalized_score') or 0.0),
        reverse=True
    )
    heatrisk_counts = {str(level): 0 for level in range(5)}
    for rank, row in enumerate(rankings, start=1):
        row['rank'] = rank
        heatrisk_counts[str(row['heatrisk_level'])] += 1
    return CommunityRanking(
        rows=rankings,
        matrix=impact_likelihood_matrix(rankings),
        heatrisk_counts=heatrisk_counts,
        equity=_equity_summary(rankings),
    )

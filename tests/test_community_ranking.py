"""社区分位、精度与缺失分量的计算契约。"""
from copy import deepcopy

from services.community_history import calculate_community_history
from services.community_ranking import impact_likelihood_matrix, rank_communities


def test_missing_history_keeps_zero_matrix_distinct_from_no_communities():
    scores = [{'community': '甲', 'population': 100, 'normalized_score': 0.0}]
    history = calculate_community_history(scores, {}, matched_records=0, window_days=30)
    original = deepcopy((scores, history))
    ranked = rank_communities(scores, history)
    assert (scores, history) == original
    row = ranked.rows[0]
    assert row['risk_index'] == 21.9
    assert row['equity_stratum'] == 'Q3'
    assert row['likelihood_bucket'] is row['matrix_score'] is None
    assert [n for group in ranked.matrix['counts'].values() for n in group.values()] == [0] * 16
    assert impact_likelihood_matrix([])['counts'] == {}


def test_ties_preserve_input_order_but_levels_use_unrounded_scores():
    scores = [
        {'community': name, 'population': 100, 'normalized_score': hazard}
        for name, hazard in [('甲', 32.2), ('乙', 32.25)]
    ]
    history = calculate_community_history(scores, {}, matched_records=0, window_days=30)
    ranked = rank_communities(scores, history)
    assert [(r['community'], r['risk_index'], r['heatrisk_level']) for r in ranked.rows] == [
        ('甲', 40.0, 1), ('乙', 40.0, 2),
    ]
    assert ranked.heatrisk_counts == {'0': 0, '1': 1, '2': 1, '3': 0, '4': 0}


def test_penalty_threshold_and_matrix_counts_with_history():
    scores = [{'community': name, 'population': 100, 'normalized_score': 80} for name in ('甲', '乙')]
    history = calculate_community_history(scores, {'甲': 2, '乙': 2}, matched_records=4, window_days=30)
    history.by_community['甲']['uncertainty_index'] = 70
    history.by_community['乙']['uncertainty_index'] = 69.9
    ranked = rank_communities(scores, history)
    assert [(r['community'], r['uncertainty_penalty']) for r in ranked.rows] == [('乙', 1), ('甲', 0.93)]
    assert sum(sum(group.values()) for group in ranked.matrix['counts'].values()) == 2


def test_priority_preserves_order_and_distinct_direct_and_fallback_limits():
    scores = [
        {'community': str(i), 'population': 100, 'normalized_score': 90,
         'elderly_ratio': i / 40, 'heat_island_index': i / 40, 'green_space_ratio': 1 - i / 40}
        for i in range(40)
    ]
    history = calculate_community_history(scores, {}, matched_records=0, window_days=30)
    ranked = rank_communities(scores, history)
    assert [row['community'] for row in ranked.equity['priority_communities']] == [
        str(i) for i in range(39, 31, -1)
    ]
    for row in scores:
        row['normalized_score'] = 0
    # 风险第一名脆弱性最低，候补名单必须按加权值重排。
    scores[0]['normalized_score'] = 90
    ranked = rank_communities(scores, history)
    assert ranked.rows[0]['community'] == '0'
    assert [row['community'] for row in ranked.equity['priority_communities']] == [
        str(i) for i in range(39, 34, -1)
    ]


def test_complete_level_legend_and_metric_explanation_use_unrounded_intervals():
    from core.community_levels import COMMUNITY_LEVEL_NOTE, community_level_from_index, community_level_legend
    from core.metric_explanations import METRIC_EXPLANATIONS

    legend = community_level_legend()
    expected = [
        ('最小', '#16a34a', '0 ≤ 指数 < 20'), ('轻微', '#84cc16', '20 ≤ 指数 < 40'),
        ('中等', '#f59e0b', '40 ≤ 指数 < 60'), ('高', '#dc2626', '60 ≤ 指数 < 80'),
        ('极高', '#7f1d1d', '80 ≤ 指数 ≤ 100'),
    ]
    for level, (name, color, interval) in enumerate(expected):
        assert legend[level] == {
            'level': level, 'name': name, 'color': color,
            'description': f'{interval}：项目综合风险等级 {level}（{name}）',
        }
    thresholds = METRIC_EXPLANATIONS['community_risk_index']['thresholds']
    assert thresholds == [COMMUNITY_LEVEL_NOTE, *(grade['description'] for grade in legend)]
    for value, expected_level in [
        (0, 0), (19.999, 0), (20, 1), (39.999, 1), (40, 2), (59.96, 2),
        (60, 3), (79.999, 3), (80, 4), (100, 4),
    ]:
        name, color, _ = expected[expected_level]
        assert community_level_from_index(value) == (expected_level, name, color)


def test_empty_community_map_renders_the_server_level_legend(client, db_session):
    import json
    import re

    from core.community_levels import COMMUNITY_LEVEL_NOTE, community_level_legend
    from core.db_models import User

    user = User(username='qa_level_legend', role='admin', password_hash='unused')
    db_session.add(user)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    response = client.get('/community-risk')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    declaration = re.search(r'const heatLevels = (\[.*?\]);', html, re.DOTALL)
    assert declaration and json.loads(declaration.group(1)) == community_level_legend()
    assert COMMUNITY_LEVEL_NOTE in html

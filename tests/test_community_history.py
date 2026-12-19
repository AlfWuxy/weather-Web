from datetime import date, datetime
from types import SimpleNamespace

import pytest

from services.community_history import calculate_community_history


def _communities(populations, coords=None):
    if coords is None:
        coords = [(116.3 + idx * 0.007, 29.35) for idx in range(len(populations))]
    return [
        {'community': str(idx), 'population': pop, 'longitude': lon, 'latitude': lat}
        for idx, (pop, (lon, lat)) in enumerate(zip(populations, coords, strict=True))
    ]


def _history(communities, counts):
    return calculate_community_history(
        communities, counts, matched_records=sum(counts.values()), window_days=17,
    )


@pytest.mark.parametrize(('populations', 'counts'), [([100, 200], {}), ([0, 0], {'1': 4})])
def test_missing_history_requires_both_matches_and_population(populations, counts):
    result = _history(_communities(populations), counts)
    assert not result.available
    assert result.baseline_rate_per_person_day is None
    assert result.median_uncertainty_index is None
    assert result.hotspot_counts['数据不足'] == 2
    for row in result.by_community.values():
        assert not row['historical_component_available']
        assert row['certainty'] == 'unavailable'
        assert row['hotspot_category'] == '数据不足'
        for field in (
            'observed_cases', 'expected_cases', 'sir', 'ci_low', 'ci_high', 'smoothed_sir',
            'probability_exceed_baseline', 'burden_percentile', 'uncertainty_index', 'hotspot_p', 'hotspot_z',
        ):
            assert row[field] is None


def test_observed_zero_and_rank_ties_use_rounded_burdens():
    communities = _communities([8000, 10000, 10001, 13000])
    original = [dict(row) for row in communities]
    result = _history(iter(communities), {'1': 4, '2': 4, '3': 9})
    assert communities == original
    assert result.available and result.window_days == 17
    assert result.baseline_rate_per_person_day == 17 / (41001 * 17)
    assert result.median_uncertainty_index == 74.3
    zero, first, second, last = result.by_community.values()
    assert (zero['observed_cases'], zero['expected_cases'], zero['sir'], zero['ci_low'], zero['ci_high']) == (
        0, 3.317, 0.0, 0.0, 0.904,
    )
    assert (zero['smoothed_sir'], zero['probability_exceed_baseline'], zero['uncertainty_index']) == (0.746, 0.0363, 35.1)
    assert (first['expected_cases'], second['expected_cases']) == (4.146, 4.147)
    assert first['smoothed_sir'] == second['smoothed_sir'] == 0.989
    assert [row['burden_percentile'] for row in (zero, first, second, last)] == [12.5, 50.0, 50.0, 87.5]
    assert (last['ci_low'], last['ci_high'], last['probability_exceed_baseline']) == (0.762, 3.17, 0.938)


def test_one_community_without_population_keeps_observations_and_neutral_rank():
    result = _history(_communities([800, 0, 300, 500]), {'0': 1, '1': 8, '2': 3})
    assert result.baseline_rate_per_person_day == 12 / (1600 * 17)
    row = result.by_community['1']
    assert row['historical_component_available'] and row['observed_cases'] == 8
    assert all(row[field] is None for field in ('expected_cases', 'sir', 'ci_low', 'ci_high', 'smoothed_sir'))
    assert (row['certainty'], row['uncertainty_index']) == ('low', 100.0)
    assert (row['probability_exceed_baseline'], row['burden_percentile']) == (0.5, 50.0)
    assert row['hotspot_category'] == '样本不足'


def test_constant_burdens_and_missing_coordinates():
    communities = _communities([100] * 4)
    communities[-1]['latitude'] = None
    counts = {row['community']: 4 for row in communities}
    result = _history(communities, counts)
    for name in ('0', '1', '2'):
        row = result.by_community[name]
        assert (row['hotspot_category'], row['hotspot_z'], row['hotspot_p']) == ('无显著', 0.0, 1.0)
    missing = result.by_community['3']
    assert (missing['hotspot_category'], missing['hotspot_z'], missing['hotspot_p']) == ('样本不足', None, None)
    assert missing['burden_percentile'] == 50.0
    two = _history(communities[:2], {'0': 4, '1': 2})
    assert two.hotspot_counts['样本不足'] == 2


def test_hotspot_cluster_and_isolated_nearest_neighbor():
    coords = [(116.3 + (i // 4) * 0.08 + (i % 4) * 0.0004, 29.35) for i in range(15)] + [(117.6, 30.15)]
    counts = [36, 34, 37, 35, 1, 2, 3, 1, 1, 2, 3, 1, 1, 2, 3, 2]
    result = _history(_communities([800] * 16, coords), {str(i): count for i, count in enumerate(counts)})
    assert result.hotspot_counts['热点(99%)'] == 4
    for i in range(4):
        row = result.by_community[str(i)]
        assert (row['hotspot_category'], row['hotspot_z'], row['hotspot_p']) == ('热点(99%)', 3.866, 0.0001)
        assert row['hotspot_q'] <= 0.01
    isolated = result.by_community['15']
    assert (isolated['hotspot_category'], isolated['hotspot_z'], isolated['hotspot_p']) == ('无显著', -0.777, 0.4374)
    assert isolated['hotspot_q'] > 0.05


def test_equidistant_neighbors_follow_input_order():
    longitudes = [116.35, 116.35, 116.3, 116.3004, 116.3008, 116.3012, 116.55]
    communities = _communities([100] * 7, [(lon, 29.35) for lon in longitudes])
    counts = {str(i): n for i, n in enumerate([1, 40, 2, 2, 2, 2, 6])}
    assert _history(communities, counts).by_community['6']['hotspot_z'] == -0.511
    reordered = [communities[1], communities[0], *communities[2:]]
    result = _history(reordered, counts)
    assert list(result.by_community) == [row['community'] for row in reordered]
    assert result.by_community['6']['hotspot_z'] == 1.776


def test_map_weights_scoped_percentiles_before_rounding(db_session, monkeypatch):
    from core.db_models import Community, MedicalRecord
    from services.community_risk_service import CommunityRiskService

    names = ['甲村', '乙村', '丙村', '范围外']
    for i, (name, count) in enumerate(zip(names, [1, 3, 5, 20], strict=True)):
        db_session.add(Community(
            name=name, population=1000, elderly_ratio=0.3, chronic_disease_ratio=0.1 * (i + 1),
        ))
        db_session.add_all(
            MedicalRecord(community=name, visit_time=datetime(2026, 7, 19, 3), disease_category='合成病种')
            for _ in range(count)
        )
    db_session.commit()
    fixed_weather = SimpleNamespace(calculate_rr=lambda temperature: (1.25, {}))
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: fixed_weather)
    result = CommunityRiskService().generate_community_risk_map(
        {'temperature': 32}, target_date=date(2026, 7, 19), window_days=17,
        disease_filter='合成病种', community_scope=names[:3],
    )
    summary = result['summary']
    assert summary['matched_records'] == summary['total_records'] == 9
    rows = {row['community']: row for row in result['rankings']}
    assert set(rows) == set(names[:3])
    assert all(row['expected_cases'] == 3.0 and row['certainty'] == 'medium' for row in rows.values())
    assert (rows['甲村']['burden_percentile'], rows['甲村']['risk_contributions']['burden']) == (16.7, 3.33)
    assert (rows['丙村']['burden_percentile'], rows['丙村']['risk_contributions']['burden']) == (83.3, 16.67)
    # 慢病率现已透传，且无坐标社区使用统一中性空间默认值，SVI 权重自动归一至敏感性主题。
    assert rows['甲村']['chronic_disease_ratio'] == pytest.approx(0.1)
    assert rows['乙村']['chronic_disease_ratio'] == pytest.approx(0.2)
    assert rows['丙村']['chronic_disease_ratio'] == pytest.approx(0.3)
    assert rows['甲村']['theme_scores']['sensitivity'] == pytest.approx(16.7)
    assert rows['乙村']['theme_scores']['sensitivity'] == pytest.approx(50.0)
    assert rows['丙村']['theme_scores']['sensitivity'] == pytest.approx(83.3)
    assert all(
        row['svi_weights'] == {'sensitivity': 1.0, 'exposure': 0.0, 'adaptive_gap': 0.0}
        for row in rows.values()
    )
    assert rows['甲村']['vulnerability_index'] != rows['丙村']['vulnerability_index']

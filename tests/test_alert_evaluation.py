"""在固定当地日期下验证预警复盘的就诊样本与评估窗口。"""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.alert_evaluation import threshold_quantile
from services.alert_reports import VisitBaselines
from services.analysis_statistics import brier_score_from_pairs, corr_with_ci, roc_auc_from_pairs, rr_with_ci


def test_local_and_county_baselines_keep_missing_days_and_first_peak():
    start = date(2025, 1, 2)
    records = [SimpleNamespace(community=name, visit_time=datetime(2025, 1, day, 16, tzinfo=timezone.utc))
               for day, name in [(1, ' 甲 '), (1, '乙'), (3, '甲')]]
    samples = VisitBaselines(records, start, start + timedelta(days=2))
    local = samples.for_location('甲')
    assert local.positive_counts == [1, 1] and local.window_days == 3
    assert local.threshold(0.90, 3) is None
    observed = local.observe(start, 2, local.threshold(0.90, 2))
    assert observed.outcome == 'hit' and observed.lead_hours == 0
    assert observed.peak_day == observed.first_hit_day == start
    assert [point['visits'] for point in observed.window_points] == [1, 0, 1]
    assert samples.for_location('未覆盖').is_global
    assert samples.for_event('__GLOBAL__').daily[start] == 2
    assert samples.for_event('未覆盖') is None


def test_probability_statistics_keep_ties_and_undefined_values():
    assert threshold_quantile('invalid') == 0.90
    assert threshold_quantile(0.86) == 0.85
    assert rr_with_ci(0, 2) == (0, 0, 1.5)
    assert corr_with_ci([1, 1], [2, 2]) == (None, None, None)
    assert roc_auc_from_pairs([{'probability': 0.6, 'observed': y} for y in (0, 1)]) == 0.5


def test_brier_score_weights_each_observation_across_weeks():
    first = [{'probability': 0.2, 'observed': y} for y in (1, 0)]
    second = [{'probability': 0.9, 'observed': 1}]
    assert brier_score_from_pairs([]) is None
    assert brier_score_from_pairs(first) == pytest.approx(0.34)
    assert brier_score_from_pairs(second) == pytest.approx(0.01)
    assert brier_score_from_pairs(first + second) == pytest.approx(0.23)
    assert roc_auc_from_pairs(second) is None


def test_sparse_communities_store_only_observed_days_and_match_padded_quantiles():
    from services.analysis_statistics import percentile

    start = date(2023, 1, 1)
    end = start + timedelta(days=999)
    day = datetime(2023, 1, 1, 8, tzinfo=timezone.utc)
    records = [SimpleNamespace(community=str(index), visit_time=day) for index in range(100)]
    samples = VisitBaselines(records, start, end)
    assert sum(len(sample.positive_counts) for sample in samples.locations.values()) == len(records)
    for sample in (samples.county, samples.for_location('0')):
        original = [0] * 999 + [sum(sample.daily.values())]
        for q in (0, 0.5, 0.90, 0.9995, 1):
            assert sample.threshold(q, 1) == percentile(original, q)


@pytest.mark.parametrize('left,right,expected', [
    ([], [], None), ([1], [1], None), ([1, 2], [1], None),
    ([3, 3], [2, 4], None), ([1, 2, 3], [3, 2, 1], -1.0),
    ([1, 2, 3], [1, 0, 1], 0.0),
])
def test_pearson_legacy_entry_points_share_the_calculation(left, right, expected):
    from core import analytics, helpers
    from services import analysis_statistics

    assert analytics.pearson_corr is helpers.pearson_corr is analysis_statistics.pearson_corr
    result = analytics.pearson_corr(left, right)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)

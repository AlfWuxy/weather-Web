"""在固定当地日期下验证预警复盘的就诊样本与评估窗口。"""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from services.alert_evaluation import VisitBaselines, threshold_quantile
from services.analysis_statistics import corr_with_ci, roc_auc_from_pairs, rr_with_ci


def test_local_and_county_baselines_keep_missing_days_and_first_peak():
    start = date(2025, 1, 2)
    records = [SimpleNamespace(community=name, visit_time=datetime(2025, 1, day, 16, tzinfo=timezone.utc))
               for day, name in [(1, ' 甲 '), (1, '乙'), (3, '甲')]]
    samples = VisitBaselines(records, start, start + timedelta(days=2))
    local = samples.for_location('甲')
    assert local.sorted_counts == [0, 1, 1]
    assert local.threshold(0.90, 3) is None
    observed = local.observe(start, 2, 0.90, 2)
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

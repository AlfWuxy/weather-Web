"""固定分析口径，缺少温度与缺少湿度的日期按各自规则入组。"""
from datetime import date, timedelta

import pytest

from services.exposure_analysis import ExposureSeries


def test_incomplete_weather_preserves_distinct_denominators():
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(5)]
    weather = {day: {'temperature': 0, 'humidity': 65} for day in days}
    weather[days[1]]['humidity'] = None
    weather[days[-1]]['temperature'] = None
    series = ExposureSeries(days[0], days[-1], {days[0]: 2, days[-1]: 1}, weather)
    heatmap = series.heatmap(lag_window=0, binning='fixed', min_days=1)
    summary = heatmap['data_summary']
    assert summary['weather_days'] == 5
    assert summary['valid_exposure_days'] == 3
    assert summary['baseline_daily_rate'] == 1
    assert heatmap['heatmap_rows'][2][3]['days'] == 3

    lag, thresholds = series.lag(max_lag=7, min_days=1)
    assert thresholds == (0, 0)
    assert lag['data_summary']['weather_days'] == 4
    assert lag['data_summary']['overall_baseline'] == pytest.approx(3 / 5)
    assert [row['sample_days'] for row in lag['cumulative_results']] == [4, 1, 0]
    assert lag['cumulative_results'][-1]['heat_rr'] is None
    assert lag['lag_results'][0]['heat_days'] == lag['lag_results'][0]['cold_days'] == 4


def test_lag_uses_prior_weather_but_only_counts_visits_in_range():
    day = date(2025, 1, 10)
    series = ExposureSeries(day, day, {day: 2}, {
        day - timedelta(days=1): {'temperature': -5},
        day: {'temperature': 25},
    })
    report, thresholds = series.lag(max_lag=7, min_days=1)
    assert thresholds == pytest.approx((-2, 22))
    assert report['lag_results'][1]['cold_rr'] == 1
    assert report['lag_results'][0]['heat_rr'] == 1
    assert report['action_semantics']['peak_type'] == '热暴露'
    assert report['action_semantics']['peak_lag'] == 0
    assert report['cumulative_results'][0]['cold_rr'] == 1
    assert report['cumulative_results'][1]['sample_days'] == 0


def test_no_cases_has_no_relative_risk_or_peak():
    day = date(2025, 1, 10)
    series = ExposureSeries(day, day, {}, {day: {'temperature': 0, 'humidity': 0}})
    report, _ = series.lag(max_lag=7, min_days=1)
    assert report['action_semantics']['peak_rr'] is None
    assert report['lag_results'][0]['heat_rr'] is None
    report = series.heatmap(lag_window=0, binning='quantile', min_days=1)
    assert report['heatmap_rows'][2][0]['rr'] is None
    assert report['top_risk_cells'] == []

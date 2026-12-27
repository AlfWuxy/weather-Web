from datetime import date

import pandas as pd
import pytest

from services.dlnm_risk_service import DLNMRiskService


@pytest.fixture
def service(monkeypatch):
    def load_weather(model):
        model.weather_df = pd.DataFrame()

    def load_visits(model):
        model.daily_visits = pd.DataFrame()
        model.medical_df = pd.DataFrame()

    monkeypatch.setattr(DLNMRiskService, '_load_weather_data', load_weather)
    monkeypatch.setattr(DLNMRiskService, '_load_medical_data', load_visits)
    return DLNMRiskService(use_profile=False)


def test_lags_follow_matched_rows_and_threshold_uses_all_matched_minima(service):
    dates = pd.date_range('2000-01-29', periods=12)
    service.max_lag = 2
    service.weather_df = pd.DataFrame({
        'date': dates,
        'tmean': ['20', '21', '22', '99', '24', '25', '缺测', '27', '28', '29', '30', '31'],
        'tmin': ['40', '38', None, '200', '2', '11', '35', '缺测', '175', None, '14', '12'],
    }).drop(index=8).iloc[::-1]
    service.daily_visits = pd.DataFrame({
        'date': dates,
        'visits': [1, 2, 3, 4, None, 6, 7, 8, 9, 10, 11, 12],
    }).drop(index=3).sample(frac=1, random_state=1)

    merged = service._merge_data()

    cols = ['date', 'month', 'visits', 'tmean', 'tmean_lag0', 'tmean_lag1', 'tmean_lag2']
    # 原始列之外只生成月份和平均气温滞后项，夜温仅用于确定阈值。
    source_cols = set(service.weather_df) | set(service.daily_visits)
    assert set(merged) == source_cols | {'month', 'tmean_lag0', 'tmean_lag1', 'tmean_lag2'}
    assert list(merged[cols].itertuples(index=False, name=None)) == [
        (date(2000, 1, 31), 1, 3, 22, 22, 21, 20),
        (date(2000, 2, 3), 2, 6, 25, 25, 24, 22),
        (date(2000, 2, 8), 2, 11, 30, 30, 29, 27),
        (date(2000, 2, 9), 2, 12, 31, 31, 30, 29),
    ]
    assert service.get_risk_thresholds()['hot_night_threshold'] == pytest.approx(38.8)


@pytest.mark.parametrize('tmin', [None, ['缺测', None, pd.NA]], ids=['absent', 'invalid'])
def test_unavailable_minimum_keeps_default_or_previous_threshold(service, tmin):
    dates = pd.date_range('2000-03-01', periods=3)
    service.max_lag = 1
    service.weather_df = pd.DataFrame({'date': dates, 'tmean': [11, 13, 12]})
    if tmin is not None:
        service.weather_df['tmin'] = tmin
    service.daily_visits = pd.DataFrame({'date': dates, 'visits': [3, 4, 5]})

    assert len(service._merge_data()) == 2
    assert service.tmin_p90 is None
    assert service.get_risk_thresholds()['hot_night_threshold'] == 22

    service.tmin_p90 = 0.0
    assert len(service._merge_data()) == 2
    assert service.get_risk_thresholds()['hot_night_threshold'] == 0.0


@pytest.mark.parametrize(('max_lag', 'tmin'), [
    (-1, ['1', '2', '3']),
    (1, [True, False, True]),
], ids=['empty-lag-window', 'boolean-quantile'])
def test_invalid_minimum_quantile_keeps_previous_threshold(service, max_lag, tmin):
    dates = pd.date_range('2000-03-01', periods=3)
    service.max_lag = max_lag
    service.tmin_p90 = 19.5
    service.weather_df = pd.DataFrame({'date': dates, 'tmean': [11, 13, 12], 'tmin': tmin})
    service.daily_visits = pd.DataFrame({'date': dates, 'visits': [3, 4, 5]})

    assert service._merge_data().empty
    assert service.get_risk_thresholds()['hot_night_threshold'] == 19.5


def test_training_reproduces_synthetic_thresholds_seasonal_factor_and_prediction(service):
    dates = pd.date_range('2000-01-01', periods=180)
    cycle = [i % 23 for i in range(len(dates))]
    service.weather_df = pd.DataFrame({
        'date': dates, 'tmean': [13 + i for i in cycle], 'tmin': [7 + i for i in cycle],
    }).iloc[::-1]
    service.daily_visits = pd.DataFrame({'date': dates, 'visits': [2 + (i - 8) ** 2 % 13 for i in cycle]})

    service._train_model()

    summary = service.get_model_summary()
    assert summary['risk_thresholds'] == pytest.approx({
        'heat_extreme': 34, 'heat_warning': 33, 'cold_warning': 15, 'cold_extreme': 14,
        'mmt': 22.125, 'hot_night_threshold': 27,
    })
    assert summary['seasonal_factors'][2] == pytest.approx(0.9672660098522167)
    rr, _ = service.calculate_rr(30, [29, 26, 23], disease_type='cardiovascular', age=65)
    assert rr == pytest.approx(1.4188195203969516)

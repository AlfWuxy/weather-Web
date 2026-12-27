import traceback
from datetime import date
from unittest.mock import Mock

import pandas as pd
import pytest

from scripts import backtest_forecast
from services import forecast_service


@pytest.fixture
def date_reader(tmp_path, monkeypatch):
    monkeypatch.setattr(forecast_service, '__file__', str(tmp_path / 'services' / 'forecast_service.py'))
    monkeypatch.setattr(backtest_forecast, '__file__', str(tmp_path / 'scripts' / 'backtest_forecast.py'))
    monkeypatch.delenv('MEDICAL_DATA_PATH', raising=False)
    monkeypatch.delenv('BACKTEST_MAX_DAYS', raising=False)
    source = tmp_path / 'data' / 'research' / '数据.xlsx'
    source.parent.mkdir(parents=True)
    source.touch()

    times = [
        '2024-01-04 18:00', '2024-01-01 23:59', None, '2024-01-02 00:01',
        '2024-01-04 10:00', '2024-01-01 12:10', '2024-01-04 09:00',
    ]
    reader = Mock(side_effect=lambda *args, **kwargs: pd.DataFrame({5: times}))
    monkeypatch.setattr(pd, 'read_excel', reader)

    def load_weather(service):
        service.weather_history = pd.DataFrame({
            'date': pd.to_datetime(['2024-01-01', '2024-01-02', '2024-01-04']),
            'tmean': [15, 20, 25],
        })

    monkeypatch.setattr(forecast_service.ForecastService, '_load_historical_data', load_weather)
    return reader


@pytest.mark.parametrize('configured', [None, '', 'custom.xlsx'], ids=['default', 'empty', 'override'])
def test_reader_keeps_date_order_and_only_reads_time_column(configured, date_reader, tmp_path, monkeypatch):
    source = tmp_path / 'data' / 'research' / '数据.xlsx'
    if configured:
        source = tmp_path / configured
        source.touch()
        monkeypatch.setenv('MEDICAL_DATA_PATH', str(source))
    elif configured == '':
        monkeypatch.setenv('MEDICAL_DATA_PATH', '')

    counts = forecast_service.read_daily_visit_counts()
    days = pd.Index([date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 4)], name='date')
    pd.testing.assert_series_equal(counts, pd.Series([2, 1, 3], index=days))
    date_reader.assert_called_once_with(source, header=None, usecols=[5])


def test_forecast_keeps_historical_thresholds(date_reader):
    service = forecast_service.ForecastService()
    assert (service.visit_threshold_p90, service.visit_threshold_p75) == pytest.approx((2.8, 2.5))
    assert (service.visit_mean, service.visit_std, service.max_observed_daily_visits) == (2, 1, 3)
    date_reader.assert_called_once()


def test_empty_counts_stay_empty_without_rereading(date_reader):
    service = forecast_service.ForecastService(daily_visit_counts=pd.Series(dtype='int64'))
    assert service.max_observed_daily_visits is None
    assert all(pd.isna(value) for value in (
        service.visit_threshold_p90, service.visit_threshold_p75, service.visit_mean, service.visit_std
    ))
    date_reader.assert_not_called()


def test_backtest_reads_counts_once_and_uses_them_for_thresholds(date_reader, monkeypatch, tmp_path):
    def predict(service, **kwargs):
        return {'point_estimate': service.visit_mean, 'lower_bound': 1.0, 'upper_bound': 3.0}

    monkeypatch.setattr(forecast_service.ForecastService, 'predict_daily_visits', predict)
    path, report = backtest_forecast.backtest()
    date_reader.assert_called_once_with(tmp_path / 'data' / 'research' / '数据.xlsx', header=None, usecols=[5])
    assert path.is_file()
    assert [row['actual'] for row in report['sample']] == [2, 1, 3]
    assert (report['n_days'], report['mae'], report['rmse'], report['interval_coverage']) == (3, 0.667, 0.816, 1.0)
    assert report['guardrail'] == {'max_observed_daily_visits': 3, 'cap_multiple': 2.0}


@pytest.mark.parametrize('error_type', [FileNotFoundError, ValueError], ids=['missing', 'invalid-date'])
def test_forecast_failure_defaults_and_backtest_exception(error_type, date_reader, tmp_path, monkeypatch, caplog):
    marker = 'synthetic-invalid-date'
    missing = tmp_path / 'absent-input.xlsx'
    if error_type is FileNotFoundError:
        monkeypatch.setenv('MEDICAL_DATA_PATH', str(missing))
    else:
        date_reader.side_effect = lambda *args, **kwargs: pd.DataFrame({5: ['2024-01-01 12:00', marker]})

    service = forecast_service.ForecastService()
    assert (service.visit_threshold_p90, service.visit_mean, service.visit_std, service.max_observed_daily_visits) == (
        15, 10, 5, 30
    )
    assert 'Visit thresholds calculation failed' in caplog.text
    assert marker not in caplog.text and str(missing) not in caplog.text
    with pytest.raises(error_type):
        backtest_forecast.backtest()


def test_backtest_main_date_error_omits_the_cell_from_traceback(date_reader, recwarn):
    marker = 'synthetic-private-cell'
    date_reader.side_effect = lambda *args, **kwargs: pd.DataFrame({5: ['2024-01-01 12:00', marker]})

    with pytest.raises(ValueError) as failure:
        backtest_forecast.main()

    rendered = ''.join(traceback.format_exception(failure.value))
    assert marker not in rendered
    assert str(failure.value) == '就诊时间列包含无效日期'
    assert all(marker not in str(item.message) for item in recwarn)


@pytest.mark.parametrize('error_type', [PermissionError, ValueError])
def test_backtest_main_preserves_separate_workbook_read_errors(date_reader, error_type):
    failure = error_type('工作簿读取失败')
    date_reader.side_effect = failure
    with pytest.raises(error_type) as caught:
        backtest_forecast.main()
    assert caught.value is failure

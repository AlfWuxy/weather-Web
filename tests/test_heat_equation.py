"""分段闷热指数的边界与回归算例。"""

from itertools import product

import pytest

from services.heat_action_service import HeatActionService


@pytest.mark.parametrize('temp,humidity,reference', [
    (0, 0, -2.0), (0, 90, -0.8), (20, 65, 19.9), (26.2, 99, 29.0),
    (26.6, 40, 26.5), (26.8, 90, 30.5), (27, 99, 32.7), (30, 90, 40.8),
    (35, 8, 31.6), (38, 10, 34.7), (41, 13, 38.7), (44, 4, 38.9),
    (35, 50, 40.7), (36, 72, 55.5)
])
def test_wpc_simple_regression_and_dry_humid_adjustments(temp, humidity, reference):
    assert HeatActionService()._heat_index_c(temp, humidity) == reference


def test_cool_weather_does_not_turn_into_heat_or_false_explanation():
    service = HeatActionService()
    for temp, humidity in product(range(-30, 26), range(101)):
        result = service.calculate_heat_risk(dict(
            temperature=temp, humidity=humidity, temperature_min=temp - 2, temperature_max=temp + 2,
        ), 0)
        assert result['risk_score'] == 0 and result['risk_level'] == 'low'
        assert service.build_risk_reasons(result) == []
    result = service.calculate_heat_risk(dict(
        temperature=30, humidity=90, temperature_min=26, temperature_max=36,
    ), 3)
    assert result['risk_score'] == 65 and result['risk_level'] == 'high'
    assert sum(item['weight'] for item in service.build_risk_reasons(result)) == 100


@pytest.mark.parametrize('key', ['temperature', 'temperature_min', 'temperature_max', 'humidity'])
def test_invalid_inputs_never_score_as_zero_or_full_heat(key):
    base = dict(temperature=32, temperature_min=25, temperature_max=36, humidity=60)
    service = HeatActionService()
    for bad in [None, 'NaN', 'Infinity', float('-inf'), True, -91, 101, 10 ** 500]:
        with pytest.raises(ValueError):
            service.calculate_heat_risk({**base, key: bad}, 0)
    assert service._heat_index_c(33, None) is None
    for days in [False, -1, 'nan', 1.25]:
        with pytest.raises(ValueError):
            service.calculate_heat_risk(base, days)

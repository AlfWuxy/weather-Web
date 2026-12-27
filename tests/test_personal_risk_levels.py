"""用合成原始分值核对个人评估的分层、区间和行动矩阵。"""
from unittest.mock import Mock

import pytest

from services.personal_risk_levels import personal_risk_levels


def test_saved_fields_use_unrounded_score_and_probabilities():
    levels = personal_risk_levels(69.96, (69.96, 69.96, 69.96), 40.0)
    expected = {
        'risk_score': 70.0,
        'risk_level': '中风险',
        'risk_interval': {'low': 64.0, 'high': 76.0, 'spread': 4.0, 'label': '低'},
        'risk_probabilities': {'low': 0.0004, 'medium': 0.5013, 'high': 0.4982},
        'high_risk_probability': 0.4982,
        'cap_semantics': {'severity': 'moderate', 'certainty': 'possible', 'urgency': 'expected'},
        'impact_likelihood': {
            'impact_bucket': 'high', 'likelihood_bucket': 'medium', 'matrix_score': 6,
            'impact_score': 61.0, 'likelihood_raw_score': 49.8,
            'certainty_adjustment': 0.0, 'likelihood_score': 49.8,
        },
    }
    assert list(levels) == list(expected)
    assert levels == expected


@pytest.mark.parametrize(('score', 'label', 'boundary_probability'), [
    (40.0, '中风险', 'low'), (70.0, '高风险', 'high'),
])
def test_risk_grades_and_probabilities_share_score_boundaries(score, label, boundary_probability):
    levels = personal_risk_levels(score, (score, score, score), 50.0)
    assert levels['risk_level'] == label
    assert levels['risk_probabilities'][boundary_probability] == 0.5


@pytest.mark.parametrize(('delta', 'shown_spread', 'label'), [
    (7.345, 6.0, '低'), (7.35, 6.0, '中'),
    (13.472, 11.0, '中'), (13.473, 11.0, '高'),
])
def test_uncertainty_grade_precedes_rounding(delta, shown_spread, label):
    levels = personal_risk_levels(53.0, (50.0 - delta, 50.0, 50.0 + delta), 32.0)
    assert (levels['risk_interval']['spread'], levels['risk_interval']['label']) == (shown_spread, label)


@pytest.mark.parametrize(('score', 'shown_probability', 'certainty', 'adjustment'), [
    (68.8690, 0.45, 'unlikely', -8.0), (68.8691, 0.45, 'possible', 0.0),
    (74.7195, 0.70, 'possible', 0.0), (74.7197, 0.70, 'likely', 8.0),
])
def test_cap_uses_the_unrounded_probability(score, shown_probability, certainty, adjustment):
    levels = personal_risk_levels(score, (score, score, score), 50.0)
    assert levels['high_risk_probability'] == shown_probability
    assert levels['cap_semantics']['certainty'] == certainty
    assert levels['impact_likelihood']['certainty_adjustment'] == adjustment


@pytest.mark.parametrize(('score', 'paths', 'spread', 'probability', 'urgency', 'rank'), [
    (85.04, (82.0, 100.0, 62.0), 15.52, 0.7682, 'immediate', 12),
    (85.0, (100.0, 100.0, 40.0), 28.28, 0.6739, 'future', 9),
])
def test_cap_urgency_precedes_uncertainty_adjustment(score, paths, spread, probability, urgency, rank):
    levels = personal_risk_levels(score, paths, 50.0)
    assert levels['risk_interval'] == {'low': 63.0, 'high': 100.0, 'spread': spread, 'label': '高'}
    assert levels['high_risk_probability'] == probability
    assert levels['cap_semantics'] == {'severity': 'extreme', 'certainty': 'possible', 'urgency': urgency}
    assert levels['impact_likelihood']['certainty_adjustment'] == 0.0
    assert levels['impact_likelihood']['matrix_score'] == rank


@pytest.mark.parametrize(('score', 'shown', 'impact', 'likelihood', 'adjustment'), [
    (24.96, 25.0, 'low', 'low', -8.0), (25.0, 25.0, 'medium', 'low', -8.0),
    (49.96, 50.0, 'medium', 'low', -8.0), (50.0, 50.0, 'high', 'low', -8.0),
    (74.96, 75.0, 'high', 'very_high', 8.0), (75.0, 75.0, 'very_high', 'very_high', 8.0),
])
def test_matrix_grades_before_rounding(score, shown, impact, likelihood, adjustment):
    matrix = personal_risk_levels(score, (score, score, score), score)['impact_likelihood']
    assert (matrix['impact_score'], matrix['impact_bucket']) == (shown, impact)
    assert (matrix['likelihood_bucket'], matrix['certainty_adjustment']) == (likelihood, adjustment)


@pytest.mark.parametrize(('score', 'bucket', 'rank'), [(69.999, 'medium', 6), (70.0, 'high', 9)])
def test_likelihood_axis_uses_unrounded_probability_and_score(score, bucket, rank):
    levels = personal_risk_levels(score, (70.0, 70.0, 70.0), 50.0)
    matrix = levels['impact_likelihood']
    assert levels['high_risk_probability'] == 0.5
    assert matrix['likelihood_raw_score'] == matrix['likelihood_score'] == 50.0
    assert (matrix['likelihood_bucket'], matrix['matrix_score']) == (bucket, rank)


def test_nan_comparisons_follow_the_existing_score_and_matrix_branches():
    levels = personal_risk_levels(float('nan'), (0.0, 0.0, 0.0), 0.0)
    assert levels['risk_level'] == '高风险'
    assert levels['impact_likelihood']['impact_bucket'] == 'very_high'


def test_assessment_uses_three_raw_path_scores_and_rates_aqi_once(monkeypatch):
    from services import health_risk_service

    service = health_risk_service.HealthRiskService()
    dlnm, chronic = Mock(), Mock()
    dlnm.calculate_rr.return_value = 1.34321, {}
    chronic.predict_individual_risk.return_value = {'overall_risk': {'score': 97.91}}
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: dlnm)
    monkeypatch.setattr('services.chronic_risk_service.get_chronic_service', lambda: chronic)
    monkeypatch.setattr(health_risk_service, 'identify_extreme_weather', lambda _: {'conditions': ['合成']})
    monkeypatch.setattr(
        service, '_build_community_context', lambda _: {'vulnerability_index': 58.32, 'burden_score': 22.75},
    )
    aqi = Mock(wraps=service._aqi_score)
    levels = Mock(wraps=personal_risk_levels)
    monkeypatch.setattr(service, '_aqi_score', aqi)
    monkeypatch.setattr(health_risk_service, 'personal_risk_levels', levels)

    result = service.assess_personal_weather_health_risk(
        {'age': 73}, {'temperature': 30.25, 'aqi': 135.5, 'humidity': 79.2}, {'symptom_level': 'moderate'},
    )
    aqi.assert_called_once_with(135.5)
    levels.assert_called_once()
    score, paths, screening = levels.call_args.args
    assert score == pytest.approx(46.31256864583334)
    assert paths == pytest.approx((38.216416666666674, 31.538, 42.19340833333333))
    assert screening == 32.0
    assert result['risk_probabilities'] == {'low': 0.2509, 'medium': 0.7433, 'high': 0.0059}
    assert result['risk_interval'] == {'low': 39.9, 'high': 52.7, 'spread': 4.4, 'label': '低'}

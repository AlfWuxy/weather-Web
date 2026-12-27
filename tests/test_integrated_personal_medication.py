"""闭合药物选项及独立取药准备清单的离线契约。所有档案与天气均为合成输入。"""
from collections import Counter
from itertools import combinations
import json
from types import SimpleNamespace

import pytest
from werkzeug.datastructures import MultiDict

from core.constants import MEDICATION_CLASS_ORDER
from core.db_models import FamilyMemberProfile
from core.health_profiles import (
    build_member_profile_form_payload,
    compute_member_risk,
    medication_form_error,
    profile_to_context,
)
from core.normalization import compute_layer3_vulnerability
from core.time_utils import utcnow
from services.chronic_risk_service import ChronicRiskService
from services.health_risk_service import HealthRiskService


def _profile(codes, **kwargs):
    return SimpleNamespace(
        risk_tags=None, metrics=None, weather_thresholds=None,
        medication_class_codes=json.dumps(codes) if codes is not None else None, **kwargs,
    )


def _member(codes, **kwargs):
    member = SimpleNamespace(age=65, chronic_diseases='[]')
    return compute_member_risk(member, _profile(codes, **kwargs))


def _checklist(profile, weather=None):
    result = HealthRiskService().assess_personal_weather_health_risk(
        {'age': 75, 'gender': '男', 'chronic_diseases': [], **profile}, weather,
    )
    return result['preparedness_checklist']['medication_preparedness']


def test_all_16384_checked_class_sets():
    # 每种组合只查程序逻辑，不代表真实家庭中的组合频率。
    codes = [c for c in MEDICATION_CLASS_ORDER if c != 'NONE']
    assert len(codes) == 14
    counts = Counter()
    for k in range(len(codes) + 1):
        for subset in combinations(codes, k):
            row = compute_layer3_vulnerability(0.72, subset)
            target = {'MED_NSAID', 'MED_DIURETIC', 'MED_RAAS'}
            overlap = set(subset) & target
            triple = len(overlap) == 3
            pair = len(overlap) == 2 and 'MED_NSAID' in overlap
            assert row['triple_whammy_detected'] == triple
            assert (row['medication_combination'] == 'two_classes_selected') == pair
            assert (row['medication_combination'] == 'three_classes_selected') == triple
            assert row['V_i'] >= 0.72
            alerts = [item['code'] for item in row['static_med_prep_alerts']]
            assert ('MED_COMBINATION_REVIEW' in alerts) == (pair or triple)
            counts['triple' if triple else 'pair' if pair else 'other'] += 1
    assert counts == {'triple': 2048, 'pair': 4096, 'other': 10240}


def test_combination_is_not_verified_concurrent_use():
    codes = ['MED_NSAID', 'MED_DIURETIC', 'MED_RAAS']
    selection = compute_layer3_vulnerability(0.2, codes)
    assert selection['v_med_physio'] == pytest.approx(0.12 + 0.25 + 0.15)
    chronic_service = ChronicRiskService()
    for chosen in (codes[:2], codes[::2], codes):
        result = chronic_service.predict_individual_risk(
            {'age': 65, 'medication_class_codes': chosen},
            {'temperature': 32, 'humidity': 65, 'temperature_min': 26},
        )
        alerts = [rule for rule in result['triggered_rules'] if rule['rule_id'] == 'med_triple_whammy']
        assert len(alerts) == (1 if len(chosen) == 3 else 0)
        if alerts:
            assert alerts[0]['params'] == {'selection': 'three_classes_selected'}
            assert '|' not in alerts[0]['thresholds']['medication_classes']
        assert '当前合并使用' not in str(result)
        assert any('药师' in item['advice'] for item in result['recommendations'])


@pytest.mark.parametrize('codes', [None, [], ['NONE'], ['MED_RAAS'], ['MED_INHALER']])
@pytest.mark.parametrize(('storage', 'flag'), [
    ('uncooled_high_heat', 'STORAGE_HIGH_HEAT_RISK'),
    ('unheated_frost_risk', 'STORAGE_FROST_RISK'),
    ('evap_clay_pot', 'STORAGE_EVAP_HUMIDITY_LIMIT'),
])
def test_stock_storage_and_review_are_independent_of_drug_class_and_weather(codes, storage, flag):
    inputs = {
        'medication_class_codes': codes,
        'med_storage_env_code': storage,
        'med_supply_buffer_code': 'lt_7d',
        'med_climate_review_code': 'pending_review',
    }
    weather = {'data_source': 'QWeather', 'observed_at': utcnow().isoformat(), 'temperature': 22,
               'humidity': 65, 'temperature_min': 19, 'temperature_max': 25}
    options = [_checklist(inputs, w) for w in (None, {'is_demo': True}, weather)]
    assert options[0] == options[1] == options[2]
    alerts = options[0]['alerts']
    assert {flag, 'SUPPLY_BUFFER_LT_7D', 'CLIMATE_MED_REVIEW_PENDING'} == {item['code'] for item in alerts}
    for item in alerts:
        assert '药师' in item['message']
        assert '请勿自行停药' in item['message']
        assert '冷藏' not in item['message']
        assert '失活' not in item['message']
        assert '7–14 天' not in item['message']


def test_no_scoring_jump_from_storage_or_ambient_humidity():
    for codes in (None, ['MED_INSULIN'], ['MED_RAAS'], ['NONE']):
        normal = _member(codes)
        for storage in ('uncooled_high_heat', 'unheated_frost_risk', 'evap_clay_pot'):
            changed = _member(codes, med_storage_env_code=storage, med_supply_buffer_code='lt_7d')
            assert changed['score'] == normal['score']
            assert len(changed['static_med_prep_alerts']) == 2
        for humidity in (0.0, 75.0, 75.01, 100.0, None):
            changed = compute_layer3_vulnerability(
                0.35, codes, med_storage_env_code='evap_clay_pot',
                med_supply_buffer_code='lt_7d', rh_pct=humidity, v_med_prep_override=1,
            )
            assert changed['med_prep_used_in_score'] is False
            assert changed['V_i'] == normal['layer3_vulnerability']['V_i']


@pytest.mark.parametrize(('codes', 'status'), [
    ([], 'unassessed'), (['NONE'], 'none_reported'), (['MED_RAAS', 'MED_RAAS'], 'assessed'),
    (['NONE', 'MED_DIURETIC'], 'needs_review'), (['NONE', 'unrecognized'], 'needs_review'),
    (['MED_RAAS', 'unrecognized'], 'needs_review'), ([{}], 'needs_review'),
])
def test_conflicting_selections_do_not_become_confirmed_none(codes, status):
    layer = compute_layer3_vulnerability(0.45, codes)
    assert layer['med_profile_status'] == status
    assert 'unrecognized' not in json.dumps(layer)
    profile = _member(codes)
    assert profile['med_profile_status'] == status
    assert 'unrecognized' not in json.dumps(profile)
    direct = _checklist({'medication_class_codes': codes})
    assert direct['med_profile_status'] == status
    if status == 'needs_review':
        assert layer['active_medication_codes'] == []
        assert profile['medication_class_codes'] == []
        assert 'MED_INPUT_REVIEW' in {item['code'] for item in direct['alerts']}
        assert layer['V_i'] == pytest.approx(0.45)


@pytest.mark.parametrize('raw', [
    [('medication_class_codes', 'NONE'), ('medication_class_codes', 'MED_RAAS')],
    [('medication_class_codes', 'NONE'), ('medication_class_codes', 'unrecognized')],
    [('medication_class_codes', 'unrecognized MED_RAAS')],
    [('med_supply_buffer_code', 'lt_7d'), ('med_supply_buffer_code', 'ge_14d')],
    [('med_storage_env_code', 'unrecognized')],
    [('med_climate_review_code', 'unrecognized')],
])
def test_reject_malformed_closed_fields_without_echo(raw):
    form = MultiDict(raw)
    error = medication_form_error(form)
    assert error and 'unrecognized' not in error
    assert 'unrecognized' not in json.dumps(build_member_profile_form_payload(form))


def test_do_not_parse_unknown_supply_as_a_shortage():
    med = _checklist({
        'med_supply_buffer_code': 'MED_SUPPLY_LT_3D',
        'med_storage_env_code': ['unrecognized'], 'med_climate_review_code': 'pending_review',
    })
    assert med['med_input_needs_review'] is True
    assert {item['code'] for item in med['alerts']} == {'MED_INPUT_REVIEW', 'CLIMATE_MED_REVIEW_PENDING'}
    assert 'MED_SUPPLY_LT_3D' not in json.dumps(med)
    assert 'unrecognized' not in json.dumps(med)


def test_active_fields_do_not_leak_from_invalid_selections():
    form = MultiDict([('medication_class_codes', 'NONE'), ('medication_class_codes', 'unrecognized')])
    assert build_member_profile_form_payload(form)['medication_class_codes'] is None
    assert medication_form_error(MultiDict()) is None
    assert medication_form_error(MultiDict([('medication_class_codes', 'NONE')])) is None
    invalid = FamilyMemberProfile(medication_class_codes=json.dumps(['MED_INSULIN', 'NONE']))
    assert profile_to_context(invalid)['medication_class_codes'] == []

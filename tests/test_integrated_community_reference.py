"""仅以合成社区和虚构气象报文核对登记、筛查、公共传播三条独立路径。"""
from datetime import timedelta
import json
import re

import pytest
from sqlalchemy import event

from config import DEFAULT_LOCATION
from core.db_models import Community
from core.extensions import db
from core.time_utils import today_local, utcnow
from core.weather_evidence import point_hash
from services.community_risk_cache import clear_local_community_risk_cache
from services.community_risk_service import CommunityRiskService
from services.user.community_service import _weather_publication_state


_NAME = '合成样例社区'
_HEADERS = {'X-CSRF-Token': 'test-csrf-token'}


def _weather(**override):
    stamp = utcnow().isoformat()
    sample = {
        'location': '都昌县', 'weather_point_hash': point_hash(DEFAULT_LOCATION),
        'temperature': 35, 'temperature_unit': '°C', 'observed_at': stamp,
        'temperature_max': 38, 'temperature_min': 24, 'humidity': 72, 'pressure': 1004,
        'temperature_range_date': today_local().isoformat(),
        'temperature_range_source': 'daily', 'temperature_range_updated_at': stamp,
        'temperature_estimated': False, 'weather_condition': '晴',
        'wind_speed': 7.2, 'wind_speed_unit': 'km/h',
        'data_source': 'QWeather', 'is_mock': False,
    }
    return {**sample, **override}


def _residents():
    return {
        'community': _NAME, 'scope': 'residents', 'population': 702, 'verified': True,
        'as_of': '2020-12-01', 'available_at': '2021-01-02T08:00:00+08:00',
        'indicators': {
            'elderly_ratio': 0.27, 'chronic_disease_ratio': 0,
            'medical_accessibility': 44, 'env_quality_score': 88,
        },
    }


@pytest.fixture
def registry(db_session):
    """旧导入的值均不同于核验值，确保测试能检出隐式回填。"""
    record = Community(
        name=_NAME, population=73, elderly_ratio=0.9, chronic_disease_ratio=0.95,
        vulnerability_index=78, risk_level='high', longitude=10, latitude=20,
        location='历史导入的未核验位置',
    )
    db_session.add(record)
    db_session.commit()
    return record


@pytest.fixture
def no_medical_queries(db_session, monkeypatch):
    """不读取病历或调用远端缓存。捕获查询尝试，避免异常被降级分支吞掉。"""
    monkeypatch.setattr('services.community_risk_cache._get_redis_client', lambda: None)
    clear_local_community_risk_cache()
    blocked = []

    def guard(connection, cursor, statement, parameters, context, executemany):
        if 'medical_records' in statement.lower():
            blocked.append(True)
            raise AssertionError('公开筛查不能查询病历')

    engine = db.engine
    event.listen(engine, 'before_cursor_execute', guard)
    try:
        yield
    finally:
        event.remove(engine, 'before_cursor_execute', guard)
        clear_local_community_risk_cache()
    assert not blocked


def _directory(client, prefix):
    def fetch(path):
        response = client.get(path)
        assert response.status_code == 200
        assert response.cache_control.no_store and response.cache_control.private
        assert '历史导入的未核验位置' not in response.get_data(as_text=True)
        return response

    old_map = fetch(f'{prefix}/community/risk-map').get_json()['data'][0]
    listing = fetch(f'{prefix}/community/list').get_json()['communities'][0]
    profile = fetch(f'{prefix}/community/vulnerability/{_NAME}').get_json()['community']
    page = fetch('/community-risk').get_data(as_text=True)
    embedded = json.loads(re.search(r'const communities = (.*?);\s*const communityCoords', page, re.S)[1])[0]
    return old_map, listing, profile, embedded


@pytest.mark.parametrize('prefix', ('/api', '/api/v1'))
def test_revocation_is_immediate_across_directory_and_page(
    authenticated_client, app, registry, monkeypatch, no_medical_queries, prefix,
):
    packet = _residents()
    monkeypatch.setitem(app.extensions, 'community_profile_summary', lambda *_: packet)
    original = _directory(authenticated_client, prefix)
    for row in original:
        assert row['population'] == 702 and row['population_verified']
        assert row['population_as_of'] == '2020-12-01'
        assert row['vulnerability_index'] is row.get('risk_level') is None
        assert row.get('latitude') is row.get('longitude') is None
    for row in original[1:]:
        assert row['elderly_ratio'] == 0.27 and row['chronic_disease_ratio'] == 0
    assert original[1]['vulnerability_level'] == '数据不足'
    assert original[2]['baseline_visits'] is None
    assert original[2]['green_space_ratio'] is None
    assert original[2]['vulnerability_details']['ranking_eligible'] is False

    packet['verified'] = False
    for row in _directory(authenticated_client, prefix):
        assert not row['population_verified']
        assert row['population'] is row['population_as_of'] is None
        assert row.get('elderly_ratio') is row.get('chronic_disease_ratio') is None
        assert row['vulnerability_index'] is row.get('risk_level') is None
    assert registry.population == 73 and registry.risk_level == 'high'


def test_profile_readiness_is_field_specific(app, registry, monkeypatch, no_medical_queries):
    packet = _residents()
    monkeypatch.setitem(app.extensions, 'community_profile_summary', lambda *_: packet)
    service = CommunityRiskService()
    for bad in (
        {'scope': 'visits'}, {'population': True}, {'community': '另一个社区'},
        {'available_at': '2099-01-01T00:00:00Z'}, {'note': '未知字段'},
    ):
        packet = {**_residents(), **bad}
        assert service.map_directory(include_residents=True)[0]['population'] is None

    packet = {**_residents(), 'indicators': None}
    monkeypatch.setitem(app.config, 'COMMUNITY_COORDS_GCJ', {_NAME: [116.21, 29.24]})
    index = service.map_directory(include_residents=True, detail=True)[0]
    assert index['population'] == 702 and index['population_verified']
    assert index['longitude'] == 116.21 and index['latitude'] == 29.24
    assert index['elderly_ratio'] is index['chronic_disease_ratio'] is None
    assert not index['resident_indicators_verified']


def test_missing_spatial_and_clinical_inputs_do_not_trigger_history(
    app, registry, monkeypatch, no_medical_queries,
):
    """无可匹配网格且档案缺项时，不能跌入病历统计路径。"""
    monkeypatch.setitem(app.config, 'COMMUNITY_COORDS_GCJ', {})
    monkeypatch.setitem(app.extensions, 'community_profile_summary', lambda *_: _residents())
    service = CommunityRiskService()
    monkeypatch.setattr(service, '_evaluate_macro_rr', lambda *_: pytest.fail('不应调用模型'))
    monkeypatch.setattr(service, '_collect_medical_counts', lambda *args, **kwargs: pytest.fail('不应计数'))
    result = service.generate_community_risk_map(_weather())
    summary = result['summary']
    assert summary['historical_window_queried'] is False
    assert summary['high_risk_count'] is summary['medium_risk_count'] is summary['low_risk_count'] is None
    assert summary['matched_records'] is summary['total_records'] is None
    assert summary['unmatched_records'] is summary['excluded_incomplete_profile_records'] is None
    assert summary['historical_component_available'] is False
    assert result['rankings'][0]['rank'] is None
    assert result['management_suggestions'] == []


def test_weather_publication_uses_fresh_point_and_daily_evidence(app):
    with app.app_context():
        assert _weather_publication_state(_weather(), '高风险') == ('QWeather', True)
        stale = (utcnow() - timedelta(hours=15)).isoformat()
        # 当前空气过期不影响其余字段完整的基本热提示。
        assert _weather_publication_state(_weather(air_observed_at=stale), '高风险')[1]
        for override in (
            {'weather_point_hash': point_hash('116.24,29.27')},
            {'location': '外县'}, {'observed_at': stale}, {'temperature_range_updated_at': stale},
            {'temperature_range_date': '2020-01-01'}, {'temperature_range_source': 'hourly'},
            {'temperature_estimated': True}, {'temperature_min': 40}, {'temperature_unit': 'F'},
            {'pressure': None}, {'wind_speed_unit': None}, {'wind_speed_unit': 'wrong'},
            {'is_demo': True}, {'is_mock': True}, {'is_stale': True}, {'is_forecast': True},
            {'data_source': 'Open-Meteo', 'grid_latitude': 29.27, 'grid_longitude': 116.2},
        ):
            assert not _weather_publication_state(_weather(**override), '高风险')[1], override
        for invalid in (None, '', '未分类'):
            assert not _weather_publication_state(_weather(), invalid)[1]


@pytest.mark.parametrize('failure', (None, -1, float('nan'), RuntimeError('合成测试')))
def test_model_unavailable_keeps_measured_temperature_only(app, no_medical_queries, monkeypatch, failure):
    def fail(*_):
        if isinstance(failure, Exception):
            raise failure
        return failure, 4

    service = CommunityRiskService()
    monkeypatch.setattr(service, '_evaluate_macro_rr', fail)
    result = service.generate_community_risk_map(_weather())
    weather = result['macro_weather']
    assert weather['available'] and weather['temperature'] == 35
    assert not weather['rr_available'] and weather['rr'] is None
    assert weather['lag_temperatures_used'] == 0 and not weather['used_in_ranking']
    assert result['management_suggestions'] == []


def test_shared_screening_cache_never_inherits_live_temperature(
    authenticated_client, app, no_medical_queries, monkeypatch,
):
    # 无风速时只保留独立气温。静态筛查与其缓存均不能决定当前气温。
    weather = _weather(wind_speed_unit=None)
    monkeypatch.setattr('services.api_service.get_weather_with_cache', lambda *_: (weather, False))

    def fetch():
        response = authenticated_client.post('/api/community/risk-map-v2', json={}, headers=_HEADERS)
        assert response.status_code == 200 and response.cache_control.no_store
        payload = response.get_json()
        assert payload['ranking_mode'] == 'exploratory_geospatial_screening'
        assert payload['macro_weather']['used_in_ranking'] is False
        assert payload['macro_weather']['rr'] is None
        assert payload['management_suggestions'] == []
        return payload

    first = fetch()
    assert first['summary']['analysis_date'] == today_local().isoformat()
    assert first['summary']['high_risk_count'] is first['summary']['low_risk_count'] is None
    assert first['ranking_metadata']['current_reference']['temperature'] == 35
    assert first['ranking_metadata']['current_reference']['observed_at_kind'] == 'observation'
    weather['temperature'] = 31
    second = fetch()
    assert second['cache_hit'] and second['macro_weather']['temperature'] == 31
    assert first['rankings'] == second['rankings']

    weather['observed_at'] = (utcnow() - timedelta(hours=4)).isoformat()
    stale = fetch()
    assert stale['cache_hit'] and not stale['macro_weather']['available']
    assert stale['ranking_metadata']['current_reference'] is None
    assert stale['macro_weather']['temperature'] is None
    weather = _weather(data_source='Open-Meteo', grid_latitude=29.27, grid_longitude=116.2)
    modeled = fetch()['ranking_metadata']['current_reference']
    assert modeled['observed_at_kind'] == 'model_valid_time'
    weather['weather_point_hash'] = point_hash('116.22,29.27')
    assert fetch()['ranking_metadata']['current_reference'] is None


def test_invalid_filters_stop_before_weather_or_data_queries(authenticated_client, monkeypatch):
    monkeypatch.setattr(
        'services.api_service.get_weather_with_cache',
        lambda *_: pytest.fail('输入不合格时不应查询天气'),
    )
    for payload, error in (
        ([], 'invalid_payload'), ({'analysis_date': '2025-02-29'}, 'invalid_target_date'),
        ({'analysis_date': '0001-01-01'}, 'invalid_target_date'),
        ({'analysis_date': '2026-01-01', 'target_date': '2026-01-02'}, 'invalid_target_date'),
        ({'window_days': True}, 'invalid_window_days'), ({'window_days': 30.1}, 'invalid_window_days'),
        ({'window_days': 121}, 'invalid_window_days'), ({'disease': ['general']}, 'invalid_disease'),
        ({'disease': '不允许的自由输入'}, 'invalid_disease'),
    ):
        response = authenticated_client.post('/api/v1/community/risk-map-v2', json=payload, headers=_HEADERS)
        assert response.status_code == 400
        assert response.get_json()['error'] == error
        assert '不允许的自由输入' not in response.get_data(as_text=True)


def test_local_heat_rejects_wrong_point_history_or_incomplete_model(app, monkeypatch):
    from services.user import community_service

    lookups = []
    weather = _weather(age=79, has_anticholinergic=True)
    monkeypatch.setattr(
        community_service, 'get_weather_with_cache',
        lambda label: (lookups.append(label) or weather, False),
    )
    monkeypatch.setattr(community_service, 'get_consecutive_hot_days', lambda *args, **kwargs: None)
    with app.app_context():
        assert community_service._load_heat_risk('合成外县') == ({}, None, None)
        assert not lookups
        verified, heat, label = community_service._load_heat_risk('都昌')
        assert lookups == ['都昌县']
        assert 'age' not in verified and 'has_anticholinergic' not in verified
        assert weather['age'] == 79
        assert label and heat['status'] == 'degraded' and heat['streak_status'] == 'missing'
        assert verified['wind_speed_ms'] == 2
        for invalid in (
            {'weather_point_hash': point_hash('116.24,29.27')},
            {'temperature_unit': 'F'}, {'observed_at': (utcnow() - timedelta(hours=4)).isoformat()},
            {'temperature_estimated': True}, {'temperature_range_date': '2018-05-05'},
        ):
            weather = _weather(**invalid)
            assert community_service._load_heat_risk('都昌')[1:] == (None, None)
        weather = _weather()
        for output in (
            None, {}, {'status': 'ok', 'risk_level': 'low', 'risk_score': None},
            {'status': 'unavailable', 'risk_level': 'low', 'risk_score': 0},
            {'status': 'ok', 'risk_level': [], 'risk_score': 0},
        ):
            monkeypatch.setattr(
                community_service.HeatActionService, 'calculate_heat_risk',
                lambda *args, **kwargs: output,
            )
            assert community_service._load_heat_risk('都昌')[1:] == (None, None)


def test_unrecognized_audience_cannot_borrow_the_county_for_sharing(
    client, db_session, monkeypatch, no_medical_queries,
):
    from core.db_models import User
    from services.user import community_service

    admin = User(username='synthetic_scope', role='admin')
    admin.set_password('testpass')
    db_session.add_all([admin, Community(name='合成外县'), Community(name='都昌县')])
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = admin.get_id()
        session['_fresh'] = True
    weather = _weather()
    lookups = []
    monkeypatch.setattr(
        community_service, 'get_weather_with_cache',
        lambda label: (lookups.append(label) or weather, False),
    )
    monkeypatch.setattr(community_service, 'get_consecutive_hot_days', lambda *args, **kwargs: 1)

    def page(path):
        response = client.get(path)
        assert response.status_code == 200
        return response.get_data(as_text=True)

    for path in ('/community/合成外县', '/community/合成外县/wechat', '/community/announce?community=合成外县'):
        body = page(path)
        assert '天气更新中' in body or '微信群提醒待恢复' in body
        assert 'id="detailGroupMessage"' not in body and 'id="wechatMessage"' not in body
        assert 'id="announceElder"' not in body
    assert not lookups
    assert page('/community').count('id="groupMessage-') == 1
    assert lookups == ['都昌县']
    for path, marker in (
        ('/community/都昌县', 'detailGroupMessage'),
        ('/community/都昌县/wechat', 'wechatMessage'),
        ('/community/announce?community=都昌县', 'announceElder'),
    ):
        body = page(path)
        copied = re.search(rf'<textarea[^>]+id="{marker}"[^>]*>(.*?)</textarea>', body, re.S)
        assert copied and '都昌县公共参考点，观测时间' in copied[1]

    weather = _weather(data_source='Open-Meteo', grid_latitude=29.27, grid_longitude=116.2)
    detail = page('/community/都昌县')
    assert '都昌县公共参考点，模型有效时间' in detail and 'id="detailGroupMessage"' not in detail
    assert 'id="wechatMessage"' not in page('/community/都昌县/wechat')
    assert 'id="announceElder"' not in page('/community/announce?community=都昌县')


def test_high_rank_alone_cannot_trigger_resource_or_all_clear_messages(app, no_medical_queries):
    service = CommunityRiskService()
    service.community_profiles = {_NAME: {
        'population': 702, 'elderly_ratio': 0.4, 'chronic_disease_ratio': 0.1,
        'medical_accessibility': 0.5, 'green_space_ratio': 0.2, 'heat_island_index': 0.3,
        'baseline_visits': 5,
    }}
    high = {'community': _NAME, 'rank': 1, 'ranking_eligible': True, 'risk_index': 77, 'heatrisk_level': 3}
    low = dict(high, risk_index=20, heatrisk_level=1)
    decide = service._generate_management_suggestions
    assert decide([low], _weather()) == []
    assert decide([high], _weather(is_mock=True)) == []
    assert decide([high], _weather(temperature=24, temperature_max=28)) == []
    assert decide([dict(high, ranking_eligible=False)], _weather()) == []
    suggestions = decide([high], _weather())
    assert len(suggestions) == 1 and suggestions[0]['target_communities'] == [_NAME]
    assert '出门前' in suggestions[0]['advice']
    assert '门诊' not in suggestions[0]['advice'] and '增派' not in suggestions[0]['advice']
    service.community_profiles[_NAME]['baseline_visits'] = None
    assert decide([high], _weather()) == []

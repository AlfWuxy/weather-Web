"""居民口径、登记与社区目录的隔离回归。仅用临时 SQLite 和合成参数。"""
from datetime import datetime
from pathlib import Path
import runpy

import pytest
from sqlalchemy import event

from core.db_models import Community
from core.extensions import db
from services.health_risk_service import HealthRiskService, verified_resident_profile


PACKET = {
    'community': '合成社区', 'population': 4000, 'scope': 'residents', 'verified': True,
    'as_of': '2024-12-31', 'available_at': '2025-03-01T09:00:00+08:00',
    'indicators': {'elderly_ratio': 0.25, 'chronic_disease_ratio': 0.10,
                   'medical_accessibility': 75, 'env_quality_score': 85},
}
NOW = datetime.fromisoformat('2025-03-03T12:00:00+08:00')
CSRF = {'csrf_token': 'test-csrf-token'}


@pytest.mark.parametrize('change', [
    {'community': '合成社区乙'}, {'verified': False}, {'verified': 1}, {'population': None},
    {'population': False}, {'population': 0}, {'population': -4}, {'population': '4000'},
    {'population': 2 ** 100}, {'scope': 'patients'}, {'available_at': '2025-03-01'},
    {'available_at': '2025-03-01T10:00:00'}, {'available_at': '2025-03-04T12:00:00+08:00'},
    {'as_of': '2025-03-02'}, {'as_of': '2025-02-30'}, {'as_of': 20241231},
    {'indicators': {'elderly_ratio': 0.25}}, {'note': '应丢弃的自由文本'},
])
def test_unverified_population_or_unknown_fields_are_never_used(app, change):
    with app.app_context():
        app.extensions['community_profile_summary'] = lambda *_: {**PACKET, **change}
        assert verified_resident_profile('合成社区', NOW) == {}


@pytest.mark.parametrize('bad', [None, True, -1, 1.1, float('inf'), 'unknown'])
def test_community_index_has_no_default_surrogates(bad):
    service = HealthRiskService()
    incomplete = {**PACKET['indicators'], 'elderly_ratio': bad}
    for data in [None, {}, incomplete, {'elderly_ratio': 0.25, 'chronic_disease_ratio': 0.10}]:
        result = service.calculate_community_vulnerability_index(data)
        assert result['status'] == 'unavailable'
        assert result['vulnerability_index'] is None and result['risk_level'] is None


def test_old_registry_only_matching_name_does_not_validate_values(app, db_session, monkeypatch):
    monkeypatch.setattr('services.health_risk_service.utcnow', lambda: NOW)
    db_session.add(Community(name='合成社区', population=73, vulnerability_index=58, risk_level='高',
                             elderly_ratio=0.9, chronic_disease_ratio=0.9))
    db_session.commit()
    service = HealthRiskService()
    before = service._build_community_context('合成社区')
    assert before['source'] == 'community_table'
    assert before['population'] is before['vulnerability_index'] is None
    assert before['elderly_ratio'] is before['chronic_disease_ratio'] is None
    app.extensions['community_profile_summary'] = lambda *_: PACKET
    registered = service._build_community_context('合成社区')
    assert registered['population'] == PACKET['population']
    assert registered['population_as_of'] == PACKET['as_of']
    assert registered['vulnerability_index'] == pytest.approx(18.25)
    assert registered['vulnerability_source'] == 'verified_resident_profile'
    assert not registered['used_in_score'] and not registered['burden_available']
    app.extensions['community_profile_summary'] = lambda *_: {**PACKET, 'indicators': None}
    independent = service._build_community_context('合成社区')
    assert independent['population'] == 4000 and independent['vulnerability_index'] is None


def test_community_admin_never_fills_missing_or_scores_from_partial_data(admin_client, db_session):
    page = admin_client.get('/admin/community/add').text
    assert '保存后不会自动评分' in page
    assert 'name="elderly_ratio" value="0"' not in page
    assert 'name="chronic_disease_ratio" value="0"' not in page
    path = '/admin/community/add'
    response = admin_client.post(path, data={'name': '合成社区', **CSRF}, follow_redirects=True)
    assert response.status_code == 200 and '资料不足' in response.text
    row = Community.query.filter_by(name='合成社区').one()
    assert row.population is row.elderly_ratio is row.chronic_disease_ratio is None
    assert row.vulnerability_index is row.risk_level is None
    # 已有登记的数值不因浏览管理页面而改变。修改过统计数据时，不沿用旧版分数。
    row.vulnerability_index, row.risk_level = 88, '高'
    db_session.commit()
    listing = admin_client.get('/admin/communities').text
    assert '旧档来源待核实' in listing and '>高风险</span>' not in listing
    assert row.vulnerability_index == 88
    edit = f'/admin/community/{row.id}/edit'
    response = admin_client.post(edit, data={
        'name': '合成社区', 'population': '1000', 'elderly_ratio': '0', 'chronic_disease_ratio': '0.1025',
        'medical_accessibility': '60', 'env_quality_score': '70', **CSRF,
    }, follow_redirects=True)
    assert response.status_code == 200
    db_session.refresh(row)
    assert row.population == 1000 and row.elderly_ratio == 0 and row.chronic_disease_ratio == 0.1025
    assert row.vulnerability_index is row.risk_level is None
    edit_page = admin_client.get(edit).text
    assert 'name="elderly_ratio" value="0.0"' in edit_page


@pytest.mark.parametrize('bad', [
    {'population': '1.9'}, {'population': '-3'}, {'population': '0'}, {'population': '999999999999'},
    {'elderly_ratio': 'NaN'}, {'elderly_ratio': '50'}, {'chronic_disease_ratio': '1.001'},
    {'chronic_disease_ratio': ['0.1', '0.2']},
])
def test_invalid_admin_demographics_never_write(admin_client, db_session, bad):
    response = admin_client.post('/admin/community/add', data={'name': '合成社区', **bad, **CSRF},
                                 follow_redirects=True)
    assert '常住人口请填正整数' in response.text
    assert Community.query.filter_by(name='合成社区').first() is None


def test_registry_uses_only_catalog_and_no_medical_query_or_delete(app, db_session, monkeypatch):
    # 只载入模块定义，屏蔽新应用创建，永不运行命令行总入口。
    monkeypatch.setattr('core.app.create_app', lambda **_: app)
    path = Path(__file__).resolve().parents[1] / 'services/pipelines/import_data.py'
    pipeline = runpy.run_path(str(path), run_name='test_registry_only')
    existing = Community(name='合成社区', population=4000, latitude=30, longitude=115)
    db_session.add(existing)
    db_session.commit()
    seen = []

    def audit(_connection, _cursor, statement, *_):
        seen.append(statement.lower())

    engine = db.engine
    event.listen(engine, 'before_cursor_execute', audit)
    try:
        pipeline['import_communities']()
        count = Community.query.count()
        pipeline['import_communities']()
        assert Community.query.count() == count > 1
    finally:
        event.remove(engine, 'before_cursor_execute', audit)
    assert not any(word in query for word in ('medical_records', 'delete from', 'update communities') for query in seen)
    db_session.refresh(existing)
    assert existing.population == 4000
    approved = pipeline['get_community_detail_info']()
    for row in Community.query.filter(Community.id != existing.id).all():
        assert row.name in approved
        assert row.population is row.elderly_ratio is row.chronic_disease_ratio is None
        assert row.vulnerability_index is row.risk_level is None

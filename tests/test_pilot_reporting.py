"""只使用临时库，核对试点统计与下载是否排除了同一批不可信记录。"""
import csv
import io
from datetime import timedelta

import pytest
from flask import template_rendered
from sqlalchemy import text

EXPORT = '/analysis/pilot/export.csv'
DASHBOARD = '/analysis/pilot'


def _user(session, name):
    from core.db_models import User
    user = User(username=name, password_hash='unused')
    session.add(user)
    session.flush()
    return user


def _pair(session, owner, number, **changes):
    from core.db_models import Pair
    fields = dict(caregiver_id=owner.id, community_code='registered', status='active',
                  elder_code=f'elder-{number}', short_code=f'code{number}')
    pair = Pair(**{**fields, **changes})
    session.add(pair)
    session.flush()
    return pair


def _read_dashboard(app, client):
    contexts = []

    def capture(sender, template, context, **kwargs):
        if template.name == 'analysis_pilot.html':
            contexts.append(context)

    with template_rendered.connected_to(capture, app):
        response = client.get(DASHBOARD)
    assert response.status_code == 200
    assert len(contexts) == 1
    return contexts[0]


def _read_csv(client):
    response = client.get(EXPORT + '?include_test=1')
    assert response.status_code == 200
    assert response.cache_control.no_store
    rows = csv.DictReader(io.StringIO(response.data.decode('utf-8-sig')))
    assert rows.fieldnames == ['local_date', 'event_type', 'source', 'pair_hash', 'event_count']
    return list(rows)


def test_dashboard_and_export_share_filtered_scope(app, db_session, admin_client):
    from core.db_models import AlertDelivery, UsageEvent, WeatherAlert
    from core.time_utils import utcnow

    # 只在测试库加标志列，以便同时覆盖尚无该列与已有该列的数据库。
    db_session.execute(text('ALTER TABLE pairs ADD COLUMN is_test BOOLEAN DEFAULT 0'))
    regular = _user(db_session, 'qax_regular')
    good = _pair(db_session, regular, 1, elder_code='qaX-literal-underscore-test')
    marked = _pair(db_session, regular, 2)
    ambiguous = _pair(db_session, regular, 3)
    db_session.execute(text('UPDATE pairs SET is_test=1 WHERE id=:id'), {'id': marked.id})
    db_session.execute(text('UPDATE pairs SET is_test=NULL WHERE id=:id'), {'id': ambiguous.id})
    owner_qa = _user(db_session, '  QA_hidden')
    configured = _user(db_session, 'excluded')
    app.config['ANALYTICS_TEST_USER_IDS'] = f'999, {configured.id}'
    excluded = [
        marked, ambiguous,
        _pair(db_session, regular, 4, elder_code='　Qa_test'),
        _pair(db_session, regular, 5, community_code='\tqa_test'),
        _pair(db_session, regular, 6, location_query=' qa_test'),
        _pair(db_session, owner_qa, 7),
        _pair(db_session, configured, 8),
        _pair(db_session, regular, 9, status='inactive'),
    ]
    now = utcnow()
    for pair in [good, *excluded]:
        db_session.add(UsageEvent(user_id=pair.caregiver_id, pair_id=pair.id,
                                  event_type='template_copy', source='web', created_at=now))
        alert = WeatherAlert(alert_date=now, location='合成地点', alert_type='heat')
        db_session.add(alert)
        db_session.flush()
        db_session.add(AlertDelivery(alert_id=alert.id, user_id=pair.caregiver_id,
                                     pair_id=pair.id, status='sent', channel='wxpusher',
                                     sent_at=now, delivery_token=f'synthetic-{pair.id}'))
    for owner in (configured, owner_qa, regular):
        db_session.add(UsageEvent(user_id=owner.id, event_type='template_copy',
                                  source='web', created_at=now))
    db_session.add(UsageEvent(pair_id=good.id, event_type='template_copy', source='web',
                              created_at=now + timedelta(days=1)))
    db_session.commit()
    context = _read_dashboard(app, admin_client)
    assert context['pairs_total'] == context['template_copy'] == context['push_sent'] == 1
    assert context['active_7d'] == context['active_30d'] == 1
    rows = _read_csv(admin_client)
    assert len(rows) == 1
    assert rows[0]['event_count'] == '1'


def test_location_requires_registration_and_explicit_assignment(app, db_session, admin_client):
    from core.db_models import Community

    free_address = '未登记地点-详细门牌-示例'
    for index, name in enumerate((free_address, 'registered', 'not-assigned')):
        for i in range(3):
            user = _user(db_session, f'family-{index}-{i}')
            _pair(db_session, user, 10 * index + i, community_code=name, location_query=free_address)
    db_session.add_all([Community(name='registered'), Community(name='not-assigned')])
    operator = _user(db_session, 'assigned')
    operator.role = 'community'
    operator.community = 'not-assigned'
    operator.authorized_community = 'registered'
    db_session.commit()
    app.config['ANALYTICS_MIN_LOCATION_COUNT'] = 3
    assert _read_dashboard(app, admin_client)['location_coverage'] == [
        {'location': 'registered', 'count': 3}
    ]
    app.config['ANALYTICS_MIN_LOCATION_COUNT'] = 4
    assert not _read_dashboard(app, admin_client)['location_coverage']
    assert free_address not in admin_client.get(DASHBOARD).get_data(as_text=True)


@pytest.mark.parametrize('changes', [
    {'event_type': '不明事件-示例'},
    {'source': '私人联系方式-示例'},
    {'source': None},
    {'meta_json': '{"name":"不公开-示例"}'},
    {'meta_json': '{"optin": "不公开-示例", "optin": true}'},
    {'meta_json': '{"optin":1}'},
    {'meta_json': '{"optin":true, "note":{"address":"不公开-示例"}}'},
    {'meta_json': '非结构化记录-示例'},
    {'meta_json': '[]'},
])
def test_reject_entire_download_on_unverified_data(app, db_session, admin_client, changes):
    from core.db_models import UsageEvent
    fields = dict(event_type='feedback_submitted', source='web', meta_json='{"optin":true}')
    db_session.add_all([UsageEvent(**fields), UsageEvent(**{**fields, **changes})])
    db_session.commit()
    response = admin_client.get(EXPORT)
    assert response.status_code == 409
    assert response.cache_control.no_store
    assert 'Content-Disposition' not in response.headers
    body = response.get_data(as_text=True)
    assert '示例' not in body and 'feedback_submitted' not in body and 'optin' not in body


def test_invalid_exclusion_setting_does_not_silently_include_tests(app, admin_client):
    app.config['ANALYTICS_TEST_USER_IDS'] = '7,invalid'
    for path in (DASHBOARD, EXPORT):
        response = admin_client.get(path)
        assert response.status_code == 409
        assert not response.headers.get('Content-Disposition')


def test_non_admin_cannot_read_statistics_or_download(authenticated_client):
    for path in (DASHBOARD, EXPORT):
        response = authenticated_client.get(path)
        assert response.status_code in (302, 403)
        assert 'Content-Disposition' not in response.headers


def test_hash_is_scoped_stable_and_old_metadata_is_not_exported(app, db_session, admin_client, monkeypatch):
    from core.db_models import UsageEvent
    from core.time_utils import utc_to_local_date, utcnow
    from services.pilot_reporting import UnverifiedPilotData, _pair_hash

    user = _user(db_session, 'ordinary')
    first = _pair(db_session, user, 1)
    second = _pair(db_session, user, 2)
    now = utcnow() - timedelta(days=1)
    for pair in (first, first, second):
        db_session.add(UsageEvent(event_type='feedback_submitted', source='web', pair_id=pair.id,
                                  user_id=user.id, created_at=now, meta_json='{"optin":true}'))
    db_session.commit()
    rows = _read_csv(admin_client)
    assert rows == _read_csv(admin_client)
    assert len(rows) == 2
    assert {row['local_date'] for row in rows} == {utc_to_local_date(now).isoformat()}
    assert {row['event_count'] for row in rows} == {'1', '2'}
    hashes = {r['pair_hash'] for r in rows}
    assert len(hashes) == 2 and all(len(h) == 32 for h in hashes)
    assert 'optin' not in str(rows)
    app.config['SECRET_KEY_IS_GENERATED'] = True
    assert admin_client.get(EXPORT).status_code == 409
    app.config['SECRET_KEY_IS_GENERATED'] = False
    monkeypatch.setitem(app.config, 'SECRET_KEY', 'different-test-only-serialization-key')
    assert _pair_hash(first.id) not in hashes
    app.config['SECRET_KEY'] = ''
    with pytest.raises(UnverifiedPilotData):
        _pair_hash(first.id)

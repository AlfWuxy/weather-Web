"""分页后详情定位与归属边界回归，禁止调用真实天气或地理服务。"""
import pytest


@pytest.fixture
def elder_details(app, db_session, monkeypatch):
    from core.db_models import FamilyMember, Pair, User
    from core.usage import create_api_token
    owner = User(username='paging-owner', password_hash='unused')
    other = User(username='paging-other', password_hash='unused')
    db_session.add_all([owner, other])
    db_session.flush()
    pairs = []
    for number in range(27):
        caregiver = other if number == 25 else owner
        member = FamilyMember(user_id=caregiver.id, name=f'家人{number}')
        db_session.add(member)
        db_session.flush()
        pair = Pair(caregiver_id=caregiver.id, member_id=member.id, community_code='都昌县',
                    elder_code=f'detail-{number}', short_code=f'd{number}',
                    status='inactive' if number == 26 else 'active')
        db_session.add(pair)
        pairs.append(pair)
    db_session.commit()
    calls = []
    # 不解析家庭填写的地址。一次非空列表请求最多取一次公共参考点天气。
    monkeypatch.setattr('services.location_resolver.resolve_location', lambda *_: pytest.fail('不应解析家庭地点'))
    monkeypatch.setattr('blueprints.mp_api.get_weather_with_cache',
                        lambda point: calls.append(point) or ({'is_mock': True}, True))
    app.config['PAIR_LIST_PAGE_SIZE'] = 20
    return {'pairs': [pair.id for pair in pairs], 'calls': calls, 'point': app.config['QWEATHER_CANONICAL_LOCATION'],
            'headers': {'Authorization': f'Bearer {create_api_token(owner.id)}'}}


def test_detail_lookup_reaches_historical_pair_beyond_first_twenty(client, elder_details):
    headers = elder_details['headers']
    target = elder_details['pairs'][0]
    first = client.get('/mp/api/v1/elders?page=1', headers=headers).get_json()
    assert len(first['data']) == 20 and first['has_more'] is True
    assert target not in {row['pair_id'] for row in first['data']}
    second = client.get('/mp/api/v1/elders?page=2', headers=headers).get_json()
    assert len(second['data']) == 5 and second['has_more'] is False
    assert elder_details['calls'] == [elder_details['point']] * 2
    elder_details['calls'].clear()
    detail = client.get(f'/mp/api/v1/elders?pair_id={target}&page=2', headers=headers)
    assert detail.status_code == 200
    body = detail.get_json()
    assert [row['pair_id'] for row in body['data']] == [target]
    assert body['data'][0]['member']['name'] == '家人0'
    assert body['page'] == 1 and body['has_more'] is False
    assert elder_details['calls'] == [elder_details['point']]


@pytest.mark.parametrize('target_index', [25, 26, None])
def test_detail_lookup_cannot_read_foreign_inactive_or_missing_pair(client, elder_details, target_index):
    target = elder_details['pairs'][target_index] if target_index is not None else 9223372036854775807
    response = client.get(f'/mp/api/v1/elders?pair_id={target}', headers=elder_details['headers'])
    assert response.status_code == 200
    assert response.get_json()['data'] == []
    assert response.get_json()['has_more'] is False
    assert elder_details['calls'] == []
    assert client.get(f'/mp/api/v1/elders?pair_id={target}').status_code == 401


@pytest.mark.parametrize('pair_id', ['', '0', '-1', 'text', '1.5', '9223372036854775808', '1' * 100])
def test_detail_lookup_rejects_invalid_ids_before_provider_work(client, elder_details, pair_id):
    response = client.get('/mp/api/v1/elders', query_string={'pair_id': pair_id}, headers=elder_details['headers'])
    assert response.status_code == 400
    assert response.get_json()['error'] == 'invalid_pair_id'
    assert elder_details['calls'] == []


def test_wrong_member_is_excluded_before_paging_but_unlinked_pair_is_allowed(client, db_session, elder_details):
    from core.db_models import Pair
    pairs, headers = elder_details['pairs'], elder_details['headers']
    broken = db_session.get(Pair, pairs[24])
    broken.member_id = db_session.get(Pair, pairs[25]).member_id
    broken.location_query = '错连测试字段'
    db_session.get(Pair, pairs[23]).member_id = None
    db_session.commit()

    detail = client.get(f'/mp/api/v1/elders?pair_id={pairs[24]}', headers=headers)
    assert detail.get_json()['data'] == []
    assert elder_details['calls'] == []
    first = client.get('/mp/api/v1/elders?page=1', headers=headers).get_json()
    last = client.get('/mp/api/v1/elders?page=2', headers=headers).get_json()
    assert len(first['data']) == 20 and first['has_more'] is True
    assert len(last['data']) == 4 and last['has_more'] is False
    visible = {item['pair_id']: item['member'] for item in first['data'] + last['data']}
    assert set(visible) == set(pairs[:24])
    assert visible[pairs[23]] is None
    assert '错连测试字段' not in str(first) and '家人25' not in str(first)
    assert elder_details['calls'] == [elder_details['point']] * 2


def test_mismatched_member_does_not_reach_alerts_edit_or_event_ids(client, db_session, elder_details, monkeypatch):
    from core.db_models import Pair
    pairs, headers = elder_details['pairs'], elder_details['headers']
    target = pairs[0]
    foreign = db_session.get(Pair, pairs[25]).member_id
    db_session.get(Pair, target).member_id = foreign
    db_session.commit()
    events = []
    monkeypatch.setattr('blueprints.mp_api.get_warning_snapshot', lambda *_: pytest.fail('错连时不应查询预警'))
    monkeypatch.setattr('blueprints.mp_api.log_usage_event', lambda kind, **kwargs: events.append((kind, kwargs)))
    alerts = client.get(f'/mp/api/v1/alerts?pair_id={target}', headers=headers)
    assert alerts.status_code == 404
    patch = client.patch(f'/mp/api/v1/elders/{target}', headers=headers, json={'location_query': '示例'})
    assert patch.status_code == 404 and events == []
    result = client.post('/mp/api/v1/events', headers=headers, json={
        'event_type': 'template_copy', 'pair_id': target, 'member_id': foreign,
    })
    assert result.status_code == 404 and not events


def test_unpaged_legacy_edit_and_minimal_summary_fields(client, elder_details):
    headers = elder_details["headers"]
    legacy = client.get("/mp/api/v1/elders", headers=headers).get_json()
    assert len(legacy["data"]) == 25 and not legacy["has_more"]
    result = client.get("/mp/api/v1/elders?view=summary&page=1", headers=headers).get_json()
    assert len(result["data"]) == 20 and result["has_more"]
    for row in result["data"]:
        assert set(row) == {"pair_id", "member", "today"}
        assert set(row["member"]) == {"name", "relation"}
    assert client.get("/mp/api/v1/elders?pair_id=1&pair_id=2", headers=headers).status_code == 400

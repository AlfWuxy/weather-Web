"""分页后详情定位与归属边界回归，禁止调用真实天气或地理服务。"""
from unittest.mock import Mock, call

import pytest

from tests.pair_card_page import PairCardPage


@pytest.fixture
def elder_details(app, db_session, monkeypatch):
    from core.db_models import FamilyMember, Pair, User
    from core.usage import create_api_token
    owner = User(username='paging-owner', password_hash='unused')
    other = User(username='paging-other', password_hash='unused')
    db_session.add_all([owner, other])
    db_session.flush()
    # 本人最近四个有效配对有三个地点标签，另一账号也可使用相同的地点。
    labels = {21: '南区', 22: '北区别称', 23: ' 北区 ', 24: '北区', 25: '北区'}
    pairs = []
    for number in range(27):
        caregiver = other if number == 25 else owner
        member = FamilyMember(user_id=caregiver.id, name=f'家人{number}')
        db_session.add(member)
        db_session.flush()
        pair = Pair(caregiver_id=caregiver.id, member_id=member.id, community_code='九江',
                    location_query=labels.get(number), elder_code=f'detail-{number}', short_code=f'd{number}',
                    status='inactive' if number == 26 else 'active')
        db_session.add(pair)
        pairs.append(pair)
    db_session.commit()
    resolve = Mock(return_value={'location_code': 'test-only'})
    weather = Mock(return_value=({'is_mock': True}, True))
    monkeypatch.setattr('blueprints.mp_api.resolve_location', resolve)
    monkeypatch.setattr('blueprints.mp_api.get_weather_with_cache', weather)
    app.config['PAIR_LIST_PAGE_SIZE'] = 20
    return {'pairs': [pair.id for pair in pairs], 'resolve': resolve, 'weather': weather,
            'headers': {'Authorization': f'Bearer {create_api_token(owner.id)}'},
            'other_headers': {'Authorization': f'Bearer {create_api_token(other.id)}'}}


def test_detail_lookup_reaches_historical_pair_beyond_first_twenty(client, elder_details):
    headers = elder_details['headers']
    target = elder_details['pairs'][0]
    first = client.get('/mp/api/v1/elders', headers=headers).get_json()
    assert len(first['data']) == 20 and first['has_more'] is True
    assert target not in {row['pair_id'] for row in first['data']}
    second = client.get('/mp/api/v1/elders?page=2', headers=headers).get_json()
    assert len(second['data']) == 5 and second['has_more'] is False
    elder_details['resolve'].reset_mock()
    elder_details['weather'].reset_mock()
    detail = client.get(f'/mp/api/v1/elders?pair_id={target}&page=2', headers=headers)
    assert detail.status_code == 200
    body = detail.get_json()
    assert [row['pair_id'] for row in body['data']] == [target]
    assert body['data'][0]['member']['name'] == '家人0'
    assert body['page'] == 1 and body['has_more'] is False
    elder_details['resolve'].assert_called_once_with('九江')
    elder_details['weather'].assert_called_once_with('test-only')


@pytest.mark.parametrize('target_index', [25, 26, None])
def test_detail_lookup_cannot_read_foreign_inactive_or_missing_pair(client, elder_details, target_index):
    target = elder_details['pairs'][target_index] if target_index is not None else 9223372036854775807
    response = client.get(f'/mp/api/v1/elders?pair_id={target}', headers=elder_details['headers'])
    assert response.status_code == 200
    assert response.get_json()['data'] == []
    assert response.get_json()['has_more'] is False
    assert client.get(f'/mp/api/v1/elders?pair_id={target}').status_code == 401
    elder_details['resolve'].assert_not_called()
    elder_details['weather'].assert_not_called()


@pytest.fixture
def mixed_members(db_session, elder_details):
    from core.db_models import FamilyMember, Pair

    ids = elder_details['pairs']
    # 旧库只要求成员编号存在，因而可能让本人的有效配对误指另一账号的成员。
    mismatched = db_session.get(Pair, ids[23])
    mismatched.member_id = db_session.get(Pair, ids[25]).member_id
    db_session.get(Pair, ids[22]).member_id = None
    own_member = db_session.get(FamilyMember, db_session.get(Pair, ids[24]).member_id)
    own_member.relation, own_member.gender, own_member.age = '长辈', '女', 73
    own_member.chronic_diseases = '["示例选项"]'
    db_session.commit()
    return {'owner': mismatched.caregiver_id, 'mismatched': mismatched.id,
            'unlinked': ids[22], 'own': ids[24], 'own_member_id': own_member.id,
            'foreign': ids[25], 'inactive': ids[26]}


@pytest.mark.parametrize('detail', [False, True], ids=['list', 'detail'])
def test_mp_pair_member_must_belong_to_caregiver(client, elder_details, mixed_members, detail):
    target = mixed_members['mismatched']
    response = client.get('/mp/api/v1/elders', headers=elder_details['headers'],
                          query_string={'pair_id': target} if detail else {})
    assert response.status_code == 200
    body = response.get_json()
    rows = {item['pair_id']: item for item in body['data']}
    assert set(rows[target]) == {'pair_id', 'member', 'community_code', 'location_query', 'today'}
    assert rows[target]['member'] is None
    assert rows[target]['location_query'] == ' 北区 '
    assert rows[target]['community_code'] == '九江'
    assert rows[target]['today']['is_mock'] is True
    assert body['page'] == 1
    if detail:
        assert list(rows) == [target]
        assert body['has_more'] is False
    else:
        assert body['has_more'] is True
        assert rows[mixed_members['own']]['member'] == {
            'id': mixed_members['own_member_id'], 'name': '家人24', 'relation': '长辈',
            'gender': '女', 'age': 73, 'chronic_diseases': ['示例选项'],
        }
        assert rows[mixed_members['unlinked']]['member'] is None
        assert mixed_members['foreign'] not in rows and mixed_members['inactive'] not in rows


def test_web_cards_keep_inactive_pairs_and_hide_unowned_members(client, db_session, elder_details,
                                                                mixed_members, monkeypatch):
    from flask import template_rendered
    from core.db_models import User

    from core.db_models import Pair
    from core.security import hash_short_code

    # 确认复制按钮关联正确的成员时，使用本轮可转发的有效短码。
    for name in ('own', 'mismatched', 'unlinked'):
        pair = db_session.get(Pair, mixed_members[name])
        pair.short_code = f'{pair.id:08d}'
        pair.short_code_hash = hash_short_code(pair.short_code)
    owner = db_session.get(User, mixed_members['owner'])
    owner.role = 'caregiver'
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(owner.id)
        session['_fresh'] = True
    monkeypatch.setattr('services.user.caregiver_service.resolve_location', elder_details['resolve'])
    monkeypatch.setattr('services.care_guidance.get_weather_with_cache', elder_details['weather'])
    names = {}

    def collect_cards(sender, template, context, **extra):
        names.update({card['pair'].id: card['elder_name'] for card in context['pair_cards']})

    for path in ('/pairs', '/caregiver'):
        names.clear()
        with template_rendered.connected_to(collect_cards, client.application):
            response = client.get(path)
        assert response.status_code == 200
        assert names[mixed_members['mismatched']] is None
        assert names[mixed_members['unlinked']] is None
        assert names[mixed_members['own']] == '家人24'
        assert names[mixed_members['inactive']] == '家人26'
        assert mixed_members['foreign'] not in names
        html = response.get_data(as_text=True)
        assert '家人25' not in html
        buttons = PairCardPage(html).buttons
        for pair_id, member_id in (
            (mixed_members['own'], str(mixed_members['own_member_id'])),
            (mixed_members['mismatched'], ''),
            (mixed_members['unlinked'], ''),
        ):
            emitted = sorted((button.get('data-kind', 'copy'), button['data-member-id'])
                             for button in buttons if button['data-pair-id'] == str(pair_id))
            assert emitted == [('acted', member_id), ('copy', member_id), ('reminded', member_id)]


@pytest.mark.parametrize('pair_id', ['', '0', '-1', 'text', '1.5', '9223372036854775808', '1' * 100])
def test_detail_lookup_rejects_invalid_ids_before_provider_work(client, elder_details, pair_id):
    response = client.get('/mp/api/v1/elders', query_string={'pair_id': pair_id}, headers=elder_details['headers'])
    assert response.status_code == 400
    assert response.get_json()['error'] == 'invalid_pair_id'
    elder_details['resolve'].assert_not_called()
    elder_details['weather'].assert_not_called()


@pytest.mark.parametrize('south_code,south_key', [('zone-b', 'zone-b'), ('', '南区')])
def test_elders_page_weather_calls_and_results(app, client, elder_details, south_code, south_key):
    app.config['PAIR_LIST_PAGE_SIZE'] = 4
    resolve, weather = elder_details['resolve'], elder_details['weather']
    codes = {'北区': 'zone-a', '北区别称': 'zone-a', '南区': south_code}
    resolve.side_effect = lambda label: {'location_code': codes[label]}
    observations = {
        'zone-a': {'data_source': 'QWeather', 'temperature': 0, 'temperature_min': 0},
        south_key: {'data_source': 'QWeather', 'temperature': 32, 'temperature_max': 39},
    }
    weather.side_effect = lambda key: (observations[key], False)
    unavailable = {'weather_available': False, 'trigger': None, 'temperature_min': None,
                   'temperature_max': None, 'is_mock': False}
    for maximum, trigger in ((12, 'cold'), (37, 'heat')):
        # 第二次请求应读取变化后的天气，高低温同时达线时沿用高温优先。
        resolve.reset_mock()
        weather.reset_mock()
        observations['zone-a']['temperature_max'] = maximum
        response = client.get('/mp/api/v1/elders', headers=elder_details['headers'])
        assert response.status_code == 200
        body = response.get_json()
        assert body['page'] == 1 and body['has_more'] is True
        assert [r['pair_id'] for r in body['data']] == list(reversed(elder_details['pairs'][21:25]))
        assert [r['location_query'] for r in body['data']] == ['北区', ' 北区 ', '北区别称', '南区']
        available = {'weather_available': True, 'trigger': trigger, 'temperature_min': 0,
                     'temperature_max': maximum, 'is_mock': False}
        assert [r['today'] for r in body['data']] == [available, available, available, unavailable]
        assert resolve.call_args_list == [call('北区'), call('北区别称'), call('南区')]
        assert weather.call_args_list == [call('zone-a'), call(south_key)]

    resolve.reset_mock()
    weather.reset_mock()
    other = client.get('/mp/api/v1/elders', headers=elder_details['other_headers']).get_json()
    assert [row['pair_id'] for row in other['data']] == [elder_details['pairs'][25]]
    resolve.assert_called_once_with('北区')
    weather.assert_called_once_with('zone-a')

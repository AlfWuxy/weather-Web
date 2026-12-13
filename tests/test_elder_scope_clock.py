"""合成大字页。核对家人选择、县点授权、页面时限以及不依赖天气的求助。"""

from datetime import datetime, timedelta
from html import unescape
import re
from urllib.parse import parse_qs, urlsplit

import pytest

from config import DEFAULT_LOCATION
from core.db_models import ActionEvent, Pair
from services import warning_service
from services.user import dashboard_service as dashboard
from test_integrated_alert_dashboard import local


HEADERS = {'X-CSRF-Token': 'offline', 'Accept': 'application/json'}


@pytest.fixture
def family(local, monkeypatch):
    local.calls = []

    def weather(place):
        local.calls.append(('weather', place))
        return local.raw, False

    def forecast(place, *args):
        local.calls.append(('forecast', place))
        return [], {}, None

    def warning(point):
        local.calls.append(('official', point))
        return warning_service.unavailable_snapshot()

    monkeypatch.setattr(dashboard, 'get_weather_with_cache', weather)
    monkeypatch.setattr(dashboard, '_build_dashboard_forecast_bundle', forecast)
    monkeypatch.setattr(warning_service, 'get_warning_snapshot', warning)
    monkeypatch.setattr('services.public_service._notify_help_requested', lambda *a: None)
    monkeypatch.setattr('services.user._helpers._refresh_community_daily', lambda *a: None)
    return local


def _set_location(pair, place, db_session):
    pair.community_code = pair.location_query = place
    db_session.commit()


def _post(client, path, ref=None, **body):
    if ref:
        body['care_ref'] = ref
    return client.post(path if path.startswith('/') else '/elder-mode/' + path, json=body, headers=HEADERS)


def _ref(page):
    return re.search(r'data-care-ref="([a-f0-9]{32})"', page)[1]


def _form(page, path):
    return unescape(re.search(r'action="(/elder-mode/' + path + r'\?view=[a-f0-9]{32})"', page)[1])


def _codes(page):
    return re.findall(r'name="actions_done" value="([^"]+)"', page)


@pytest.mark.parametrize('url', ['/elder-mode', '/dashboard?mode=elder'])
@pytest.mark.parametrize('place', [warning_service.FAMILY_NO_REFERENCE, '未核对地区'])
def test_opt_out_never_uses_account_weather_and_keeps_explicit_report(client, family, db_session, url, place):
    _set_location(family.pair, place, db_session)
    response = client.get(url)
    assert response.status_code == 200 and response.cache_control.no_store
    page = response.text
    assert '未使用都昌县参考点' in page and '未能核对所在地的预警' in page
    assert '天气更新中' not in page and '数据来源：QWeather' not in page
    assert not _codes(page) and not family.calls
    ref = _ref(page)
    assert _post(client, 'select', ref, action_id='water').status_code == 400
    assert _post(client, 'confirm', ref, actions_done=['water']).status_code == 400
    assert _post(client, 'confirm', actions_done=['water']).status_code == 400
    assert _post(client, 'confirm', ref).status_code == 400
    assert ActionEvent.query.filter_by(stage='self_reported').count() == 0
    assert _post(client, _form(page, 'understood'), ref).json['state']['understood']
    assert _post(client, _form(page, 'select'), ref, action_id='undecided').json['state']['action_selected']
    assert _post(client, _form(page, 'confirm'), ref, actions_done=[]).json['state']['self_reported']
    assert ActionEvent.query.filter_by(stage='self_reported').one().action_id is None
    assert _post(client, 'help', ref).json['state']['help_requested']
    assert not family.calls


@pytest.mark.parametrize('url', ['/elder-mode', '/dashboard?mode=elder'])
def test_verified_county_overrides_account_and_refresh_keeps_only_valid_selection(
    client, family, db_session, monkeypatch, url,
):
    family.user.community = '上海'
    _set_location(family.pair, warning_service.FAMILY_REFERENCES[1], db_session)

    def blocked(*args):
        pytest.fail('大字页不应按照护人地点查询或改写用户定位')

    monkeypatch.setattr(dashboard, 'get_user_location_value', blocked)
    monkeypatch.setattr(dashboard, 'ensure_user_location_valid', blocked)
    response = client.get(url + ('&' if '?' in url else '?') + 'extra=untrusted')
    assert response.status_code == 200 and response.headers['Referrer-Policy'] == 'no-referrer'
    page = response.text
    ref = _ref(page)
    assert family.calls == [('weather', '都昌县'), ('forecast', '都昌县'), ('official', DEFAULT_LOCATION)]
    assert '数据来源：QWeather（都昌县）' in page and _codes(page)
    assert family.user.community == '上海' and family.pair.location_query not in page
    assert family.pair.short_code not in page
    links = re.findall(r'href="([^"]+)">(?:重新查询|刷新查看)</a>', page)
    assert len(links) == 2
    for link in links:
        target = urlsplit(unescape(link))
        assert target.path == urlsplit(url).path
        assert parse_qs(target.query) == {**parse_qs(urlsplit(url).query), 'care': [ref]}
        assert _ref(client.get(unescape(link)).text) == ref


def test_multi_household_and_invalid_link_never_guess_a_location_or_reuse_action(client, family, db_session):
    opt_out = warning_service.FAMILY_NO_REFERENCE
    other = Pair(caregiver_id=family.user.id, community_code=opt_out, location_query=opt_out,
                 short_code='47299192', elder_code='synthetic-elsewhere', status='active', is_test=True)
    db_session.add(other)
    db_session.commit()
    initial = client.get('/elder-mode').text
    first, second = re.findall(r'<option value="([a-f0-9]{32})"', initial)
    assert '请先选择家人' in initial and 'data-care-ref=' not in initial and not family.calls
    assert not _codes(client.get('/elder-mode?care=' + first + '&care=' + second).text)
    assert not family.calls
    page = client.get('/elder-mode?care=' + first).text
    code = _codes(page)[0]
    family.calls.clear()
    second_page = client.get('/elder-mode?care=' + second).text
    assert not _codes(second_page) and not family.calls
    assert _post(client, _form(page, 'confirm'), first, actions_done=[code]).status_code == 400
    assert _post(client, 'select', second, action_id=code).status_code == 400
    assert _post(client, 'confirm', second, actions_done=[code]).status_code == 400
    assert _post(client, 'help', first).status_code == 400
    assert _post(client, 'help', second).status_code == 200
    assert ActionEvent.query.filter_by(stage='help_requested').one().pair_id == other.id
    assert ActionEvent.query.filter_by(stage='self_reported').count() == 0
    assert not family.calls


@pytest.mark.parametrize('place', [warning_service.FAMILY_REFERENCES[1], warning_service.FAMILY_NO_REFERENCE])
def test_location_change_invalidates_open_form_and_stale_link(client, family, db_session, place):
    page = client.get('/elder-mode').text
    ref, code = _ref(page), _codes(page)[0]
    _set_location(family.pair, place, db_session)
    family.calls.clear()
    assert _post(client, 'select', ref, action_id=code).status_code == 400
    assert _post(client, _form(page, 'confirm'), ref, actions_done=[code]).status_code == 400
    assert _post(client, 'confirm', actions_done=[code]).status_code == 400
    stale = client.get('/elder-mode?care=' + ref).text
    assert '请先选择家人' in stale and 'id="careTarget"' in stale and not family.calls
    updated = client.get('/elder-mode').text
    assert _ref(updated) != ref
    assert _post(client, 'confirm', ref, actions_done=[code]).status_code == 400
    assert ActionEvent.query.filter_by(stage='self_reported').count() == 0
    assert _post(client, 'help', _ref(updated)).status_code == 200


def test_location_change_during_forecast_cancels_previous_render(client, family, db_session, monkeypatch):
    def switch(*args):
        _set_location(family.pair, warning_service.FAMILY_NO_REFERENCE, db_session)
        return [], {}, None

    monkeypatch.setattr(dashboard, '_build_dashboard_forecast_bundle', switch)
    page = client.get('/elder-mode', follow_redirects=True).text
    assert '请先选择家人' in page and '数据来源：QWeather' not in page
    assert not _codes(page) and 'data-care-ref=' not in page
    assert ActionEvent.query.count() == 0


def test_only_visible_checklist_is_accepted_as_one_set(client, family):
    page = client.get('/elder-mode').text
    ref, codes = _ref(page), _codes(page)
    hidden = next(key for key in ('air_check', 'shade', 'stay_cool') if key not in codes)
    assert _post(client, 'select', ref, action_id=hidden).status_code == 400
    assert _post(client, 'confirm', ref, actions_done=[codes[0], hidden]).status_code == 400
    assert _post(client, 'confirm', ref, actions_done=[]).status_code == 400
    assert _post(client, 'confirm', ref, actions_done=['任意文字']).status_code == 400
    assert _post(client, 'confirm', ref, action_id=codes[0], actions_done=[]).status_code == 400
    assert ActionEvent.query.filter_by(stage='self_reported').count() == 0
    assert _post(client, _form(page, 'select'), ref, action_id=codes[0]).json['state']['action_selected']
    result = _post(client, _form(page, 'confirm'), ref, actions_done=codes)
    assert result.status_code == 200 and result.json['actions_done_count'] == len(codes)
    assert {e.action_id for e in ActionEvent.query.filter_by(stage='self_reported')} == set(codes)


@pytest.mark.parametrize('change', ['reopened', 'clock_back', 'expired', 'next_day'])
def test_expired_checklist_cannot_write_but_help_still_works(client, family, monkeypatch, change):
    page = client.get('/elder-mode').text
    ref, code = _ref(page), _codes(page)[0]
    expiry = datetime.fromisoformat(re.search(r'data-weather-until="([^"]+)"', page)[1])
    if change == 'reopened':
        assert _ref(client.get('/elder-mode').text) == ref
    else:
        now = {'clock_back': expiry - timedelta(days=2), 'expired': expiry, 'next_day': expiry + timedelta(days=1)}
        monkeypatch.setattr(dashboard, 'utcnow', lambda: now[change])
    assert _post(client, _form(page, 'select'), ref, action_id=code).status_code == 400
    assert _post(client, _form(page, 'confirm'), ref, actions_done=[code]).status_code == 400
    assert _post(client, 'help', ref).json['state']['help_requested']
    assert ActionEvent.query.filter_by(stage='self_reported').count() == 0
    assert ActionEvent.query.filter_by(stage='action_selected').count() == 0


def test_weather_outage_legacy_reports_are_single_household_only(client, family, db_session):
    family.raw = {}
    page = client.get('/elder-mode').text
    assert not _codes(page)
    assert _post(client, 'confirm', _ref(page), actions_done=['water']).status_code == 400
    assert _post(client, 'confirm', actions_done=['water']).json['state']['self_reported']
    assert _post(client, 'confirm', actions_done=['任意文字']).status_code == 400
    assert _post(client, 'confirm').status_code == 400
    db_session.add(Pair(caregiver_id=family.user.id, community_code='都昌', short_code='47299193',
                        elder_code='synthetic-two', status='active', is_test=True))
    db_session.commit()
    assert _post(client, 'confirm', actions_done=['shade']).status_code == 400
    assert ActionEvent.query.filter_by(stage='self_reported').one().action_id == 'water'


def test_replacing_only_household_does_not_retarget_implicit_legacy_writes(client, family, db_session):
    first = client.get('/elder-mode').text
    family.pair.status = 'inactive'
    replacement = Pair(caregiver_id=family.user.id, community_code='都昌', short_code='47299194',
                       elder_code='synthetic-new', status='active', is_test=True)
    db_session.add(replacement)
    db_session.commit()
    current = client.get('/elder-mode').text
    assert _ref(first) != _ref(current)
    assert _post(client, 'help').status_code == 400
    assert _post(client, 'confirm', actions_done=_codes(first)).status_code == 400
    assert _post(client, _form(first, 'confirm'), _ref(first), actions_done=_codes(first)).status_code == 400
    assert _post(client, _form(current, 'confirm'), _ref(current), actions_done=_codes(current)).status_code == 200
    assert _post(client, 'help', _ref(current)).status_code == 200
    assert ActionEvent.query.filter_by(stage='help_requested').one().pair_id == replacement.id


def test_empty_checklist_form_does_not_swallow_an_unrecognised_field(client, family):
    family.raw = {}
    page = client.get('/elder-mode').text
    url, form = _form(page, 'confirm'), {'care_ref': _ref(page)}
    for extra in ({'action_id': 'water'}, {'actions_done': '未显示的选项'}, {'other': 'water'}):
        assert client.post(url, data={**form, **extra}, headers=HEADERS).status_code == 400
    assert ActionEvent.query.filter_by(stage='self_reported').count() == 0
    assert client.post(url, data=form, headers=HEADERS).json['state']['self_reported']
    assert ActionEvent.query.filter_by(stage='self_reported').one().action_id is None


@pytest.mark.parametrize('hours', [-1, 3])
def test_page_delivery_rechecks_weather_deadline_after_access_log(client, family, monkeypatch, hours):
    from services import action_events

    record = action_events.record_seen

    def delayed(*args, **kwargs):
        event = record(*args, **kwargs)
        late = dashboard.utcnow() + timedelta(hours=hours)
        monkeypatch.setattr(dashboard, 'utcnow', lambda: late)
        return event

    monkeypatch.setattr(action_events, 'record_seen', delayed)
    page = client.get('/elder-mode').text
    assert '数据来源：QWeather' not in page and not _codes(page)
    assert _post(client, 'confirm', actions_done=['water']).status_code == 400
    assert _post(client, 'help', _ref(page)).json['state']['help_requested']

"""合成家庭覆盖小程序、照护网页和行动页。禁止地理编码、联网和真实投递。"""
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import re

import pytest
from sqlalchemy.dialects import postgresql, sqlite

from core.hourly_reference_points import POINTS
from services.warning_service import FAMILY_NO_REFERENCE, FAMILY_REFERENCES, reference_location, reference_pair


COUNTY = "都昌县（县级参考）"
TOWN = "都昌县周溪镇（县级参考）"
OTHER = "都昌县蔡岭镇（县级参考）"
NOW = datetime(2026, 8, 1, 8, 15, tzinfo=timezone.utc)
POINT = "116.20,29.27"
LIST = "/mp/api/v1/elders"


def test_picker_matches_closed_catalog_and_both_database_dialects():
    from core.db_models import Pair
    from utils.validators import sanitize_input

    root = Path(__file__).resolve().parents[1] / "miniprogram" / "pages" / "elder-edit"
    code = (root / "index.js").read_text(encoding="utf8")
    picker = (root / "index.wxml").read_text(encoding="utf8")
    names = re.findall(r"'([^']+)'", code.split("const TOWNS = [")[1].split("];")[0])
    assert names == [p.name for p in POINTS.values()] and len(set(names)) == 24
    assert '<picker mode="selector"' in picker and "onLocation" not in picker
    assert "天气统一使用都昌县参考点" in picker and "推送开关不变" in picker
    assert FAMILY_REFERENCES == (COUNTY, *(f"都昌县{x}（县级参考）" for x in names))
    assert COUNTY in code and FAMILY_NO_REFERENCE in code
    for field, limit in (("community_code", 100), ("location_query", 200)):
        field_type = Pair.__table__.columns[field].type
        for schema in (sqlite.dialect(), postgresql.dialect()):
            assert field_type.compile(dialect=schema) == f"VARCHAR({limit})"
        for value in (*FAMILY_REFERENCES, FAMILY_NO_REFERENCE):
            assert len(value.encode("utf8")) <= limit
            assert sanitize_input("  " + value + "  ", max_length=limit) == value


def test_only_explicit_matching_family_references_accept_the_new_town_choices():
    def allowed(region, query):
        return reference_pair(SimpleNamespace(community_code=region, location_query=query))

    for value in FAMILY_REFERENCES:
        assert allowed(value, " " + value + " ")
        assert not reference_location(value)
        for other in set(FAMILY_REFERENCES) - {value}:
            assert not allowed(value, other)
        for other in (None, "都昌县", "周溪镇", FAMILY_NO_REFERENCE, "其他村庄", "非公开字段"):
            assert not allowed(value, other) and not allowed(other, value)
    for p in POINTS.values():
        for label in (p.name, "都昌县" + p.name, p.code, "其他县" + p.name):
            assert not allowed(label, label)
    for invalid in (FAMILY_NO_REFERENCE, "其他村庄", TOWN + "其他", "周溪镇", None, 1, [], "甲" * 201):
        assert not allowed(invalid, invalid)
    assert not allowed("都昌县", "周溪镇")
    assert not allowed("都昌县", "其他村庄")
    assert not allowed("都昌县", "12.3，45.6")
    assert not allowed("都昌县", "甲" * 201)
    assert allowed("都昌县", "既有私人备注")
    assert allowed("牛家垄周村", None)
    assert allowed("九江市都昌县", "九江市都昌县")
    assert not reference_location("其他村庄")


@pytest.fixture
def county(app, client, db_session, monkeypatch):
    from blueprints import mp_api
    from core.db_models import User
    from core.usage import create_api_token
    from core.weather_evidence import point_hash
    from services import public_service
    from services.user import caregiver_service
    from services.weather_alerts import current_snapshot, project_alerts

    calls = []

    def forbid(*args, **kwargs):
        pytest.fail("不得地理编码、联网或实际投递")

    def weather(key):
        calls.append(key)
        assert key in (POINT, "都昌县")
        return dict(data_source="QWeather", is_mock=False, location="都昌县", weather_point_hash=point_hash(POINT),
                    temperature_range_source="daily", temperature_estimated=False,
                    temperature_min=0, temperature_max=35, temperature_range_date="2026-08-01",
                    temperature_range_updated_at=NOW.isoformat()), False

    def alerts(point):
        assert point == POINT
        calls.append("warning")
        payload = {"metadata": {"zeroResult": True, "attributions": ["合成机构"]}, "alerts": []}
        return current_snapshot(project_alerts(payload), NOW, NOW, NOW + timedelta(minutes=10))

    monkeypatch.setattr("requests.sessions.Session.request", forbid)
    monkeypatch.setattr("services.location_resolver.resolve_location", forbid)
    monkeypatch.setattr("services.push.wxpusher.send", forbid)
    for module in (mp_api, public_service, caregiver_service):
        monkeypatch.setattr(module, "get_weather_with_cache", weather)
    monkeypatch.setattr(mp_api, "get_warning_snapshot", alerts)
    monkeypatch.setattr(mp_api, "utcnow", lambda: NOW)
    app.config.update(QWEATHER_CANONICAL_LOCATION=POINT, PAIR_LIST_PAGE_SIZE=50)
    user = User(username="county-fixture", password_hash="unused", role="caregiver",
                wxpusher_uid="synthetic-only", push_enabled=False)
    db_session.add(user)
    db_session.commit()
    headers = {"Authorization": "Bearer " + create_api_token(user.id)}
    with client.session_transaction() as session:
        session["_user_id"] = user.get_id()
        session["_fresh"] = True
        session["_csrf_token"] = "isolated-county"

    def add(location):
        from core.db_models import Pair

        reply = client.post(LIST, headers=headers, json={"name": "演练", "location_query": location})
        assert reply.status_code == 200
        return db_session.get(Pair, reply.get_json()["data"]["pair_id"])

    def change(pair, **values):
        reply = client.patch(f"{LIST}/{pair.id}", headers=headers, json=values)
        assert reply.status_code == 200
        db_session.refresh(pair)

    return SimpleNamespace(headers=headers, calls=calls, add=add, change=change, user=user)


def test_first_person_outside_does_not_take_county_weather_or_hide_other_families(county, client):
    outside = "模拟旧地点"
    requested = [county.add(" " + value + " ") for value in sorted(FAMILY_REFERENCES)]
    outside_pair = county.add(outside)
    assert not county.user.push_enabled
    reply = client.get(f"{LIST}?view=summary&page=1", headers=county.headers)
    items = reply.get_json()["data"]
    assert items[0]["pair_id"] == outside_pair.id and not items[0]["today"]["weather_available"]
    assert len(items) == len(requested) + 1 == 26
    for row in items[1:]:
        assert row["today"]["weather_available"]
        assert row["today"]["temperature_min"] == 0
        assert row["today"]["temperature_max"] == 35
    assert county.calls == [POINT]
    assert outside not in reply.text and "location_query" not in reply.text and "community_code" not in reply.text
    assert "no-store" in reply.headers["Cache-Control"]
    for pair, expected in zip(requested, sorted(FAMILY_REFERENCES), strict=True):
        assert pair.community_code == pair.location_query == expected


def test_legacy_untouched_opt_in_and_opt_out_keep_separate_alert_consent(county, client, db_session):
    from services.push.dispatch import _subscribers

    pair = county.add("周溪镇")
    path = f"/mp/api/v1/alerts?pair_id={pair.id}&snapshot=v1"
    county.change(pair, chronic_diseases=[])
    assert pair.location_query == pair.community_code == "周溪镇"
    assert client.get(path, headers=county.headers).get_json()["data"]["scope"] == "out_of_scope"
    assert not county.calls

    county.change(pair, location_query=TOWN)
    assert not county.user.push_enabled and not _subscribers(NOW)
    body = client.get(path, headers=county.headers).get_json()["data"]
    assert body["scope"] == "reference_point" and body["location"]["query"] == "都昌县参考点"
    assert body["status"] == "empty" and county.calls == ["warning"]
    county.user.push_enabled = True
    db_session.commit()
    assert county.user.id in _subscribers(NOW)
    county.change(pair, location_query=FAMILY_NO_REFERENCE)
    assert county.user.push_enabled and not _subscribers(NOW)
    result = client.get(path, headers=county.headers).get_json()["data"]
    assert result["scope"] == "out_of_scope" and result["location"]["query"] is None
    assert county.calls == ["warning"]
    county.change(pair, location_query=OTHER)
    assert county.user.push_enabled and county.user.id in _subscribers(NOW)


def test_web_shares_one_county_lookup_but_no_legacy_private_location_or_query_substitution(county, client):
    legacy = "模拟私人备注"
    county.add(TOWN)
    county.add(COUNTY)
    pair = county.add(legacy)
    body = client.get("/pairs")
    assert body.status_code == 200 and legacy not in body.text
    assert "未使用都昌县参考点" in body.text and "请另查家人所在地的天气与预警" in body.text
    assert county.calls == ["都昌县"]
    county.calls.clear()
    detail = client.get(f"/caregiver/pair/{pair.id}")
    href = re.search(r'href="([^"]*?/caregiver/wechat_template\?[^"]+)"', detail.text)
    assert href
    link = unescape(href.group(1))
    query = parse_qs(urlsplit(link).query)
    assert "community_code" not in query and "reference" not in query
    for suffix in ("", "&community_code=都昌", "&reference=county"):
        response = client.get(link + suffix)
        assert response.status_code == 200 and legacy not in response.text
        assert "请另查家人所在地" in response.text
    assert not county.calls


def test_outside_family_action_keeps_help_without_weather_or_private_share_link(county, client):
    from core.time_utils import today_local
    from services.public_service import _build_action_context

    pair = county.add(TOWN)
    page = client.get(f"/caregiver/pair/{pair.id}")
    link = unescape(re.search(r'href="([^"]*?/caregiver/wechat_template\?[^"]+)"', page.text).group(1))
    query = parse_qs(urlsplit(link).query)
    assert query["reference"] == ["county"] and "community_code" not in query
    assert client.get(link).status_code == 200 and county.calls == ["都昌县"]
    county.change(pair, location_query=FAMILY_NO_REFERENCE)
    county.calls.clear()
    assert "请另查家人所在地" in client.get(link).text
    status, actions, resources, weather, heat, label, reasons = _build_action_context(pair, today_local())
    assert status.risk_level is weather is heat is label is None
    assert not actions and not resources and not reasons
    assert not county.calls
    reply = client.post(f"/caregiver/pair/{pair.id}/action-log",
                        data={"csrf_token": "isolated-county", "caregiver_actions": "remind"})
    assert reply.status_code == 302 and not county.calls


def test_web_uses_same_picker_and_replays_only_active_county_reference(county, app, client):
    from core.db_models import Pair

    form = client.get("/pairs").text
    options = re.search(r'<select [^>]*id="communityOptions"[^>]*>(.*?)</select>', form, re.S)
    assert options and 'selected disabled' in options.group(1)
    choices = re.findall(r'<option value="([^"]+)"', options.group(1))
    assert choices == [FAMILY_NO_REFERENCE, *FAMILY_REFERENCES, *app.config["COMMUNITY_COORDS_GCJ"]]
    assert not county.calls

    for choice in (TOWN, FAMILY_NO_REFERENCE, "模拟历史地点", "徐家湾"):
        response = client.post("/pairs", data={"location_query": choice, "csrf_token": "isolated-county"})
        assert response.status_code == 302
        pair = Pair.query.filter_by(location_query=choice).one()
        assert pair.location_query == pair.community_code == choice
        payload = client.get(f"{LIST}?view=summary&pair_id={pair.id}", headers=county.headers).get_json()
        available = choice in (TOWN, "徐家湾")
        assert payload["data"][0]["today"]["weather_available"] is available
        assert county.calls == ([POINT] if available else [])
        assert county.user.push_enabled is False
        county.calls.clear()


def test_live_action_link_follows_opt_out_without_hiding_help(county, client):
    pair = county.add(TOWN)
    detail = client.get(f"/caregiver/pair/{pair.id}").text
    link = unescape(re.search(r'href="([^"]*?/caregiver/wechat_template\?[^"]+)"', detail).group(1))
    query = parse_qs(urlsplit(link).query)
    url = "/e/" + query["token"][0] + "?short_code=" + pair.short_code
    page = client.get(url)
    # 本例只有日范围，无可核实的实况。保留所选参考范围，不能声称取得了完整天气。
    assert page.status_code == 200 and "已选都昌县参考点" in page.text
    assert "以下天气来自都昌县参考点" not in page.text and "天气请在都昌时间" not in page.text
    assert county.calls == ["都昌县"]
    county.calls.clear()
    county.change(pair, location_query=FAMILY_NO_REFERENCE)
    page = client.get(url)
    assert page.status_code == 200 and "未使用都昌县参考点" in page.text
    assert "求助" in page.text and "以下天气来自都昌县参考点" not in page.text
    assert "天气正在更新" not in page.text and "已选都昌县参考点" not in page.text and not county.calls


def test_legacy_location_is_never_a_log_field_or_shared_message(county, client, monkeypatch, caplog):
    from services.user import caregiver_service as care

    events = []
    monkeypatch.setattr(care, "log_usage_event", lambda *args, **kwargs: events.append(kwargs))
    private = "仅作模拟的历史地址"
    args = {"location_query": private, "csrf_token": "isolated-county"}
    reply = client.post("/pairs", data=args, follow_redirects=True)
    assert reply.status_code == 200 and events
    assert events[-1]["meta"] == {"weather_scope": "unconfirmed"}
    assert private not in repr(events) and private not in reply.text
    assert not county.calls

    def broken(*args, **kwargs):
        raise ValueError(private)

    monkeypatch.setattr(care, "_create_pair", broken)
    for endpoint in ("/pairs", "/caregiver/pair/create"):
        reply = client.post(endpoint, data=args)
        assert reply.status_code == 302
    assert private not in caplog.text and private not in reply.text


@pytest.mark.parametrize('change', ['withdraw', 'move', 'disabled', 'rebind', 'point'])
@pytest.mark.parametrize('detail', [False, True])
def test_scope_changes_during_weather_lookup(county, client, db_session, monkeypatch, app, detail, change):
    from blueprints import mp_api
    other = county.add(OTHER)
    pair = county.add(TOWN)
    method = 'get_warning_snapshot' if detail else 'get_weather_with_cache'
    original = getattr(mp_api, method)

    def delayed(*args, **kwargs):
        value = original(*args, **kwargs)
        if change == 'disabled':
            pair.status = 'inactive'
        elif change == 'rebind':
            pair.member_id = None
        elif change == 'point':
            monkeypatch.setitem(app.config, 'QWEATHER_CANONICAL_LOCATION', '116.30,29.27')
        else:
            pair.location_query = pair.community_code = FAMILY_NO_REFERENCE if change == 'withdraw' else OTHER
        db_session.commit()
        return value

    monkeypatch.setattr(mp_api, method, delayed)
    path = f'/mp/api/v1/alerts?pair_id={pair.id}&snapshot=v1' if detail else LIST + '?view=summary&page=1'
    result = client.get(path, headers=county.headers)
    removed = change in ('disabled', 'rebind')
    if detail:
        if removed:
            assert result.status_code == 404 and result.json.get('data') is None
        else:
            data = result.json['data']
            assert data['status'] == 'unavailable' and data['scope'] == 'out_of_scope'
            assert not data['weather']['weather_available'] and data['location']['query'] is None
    else:
        rows = {row['pair_id']: row for row in result.json['data']}
        assert rows[other.id]['today']['weather_available'] == (change != 'point')
        if removed:
            assert pair.id not in rows
        else:
            assert not rows[pair.id]['today']['weather_available']

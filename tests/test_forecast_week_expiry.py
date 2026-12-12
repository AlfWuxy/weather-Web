"""仅用合成的县级预报，复核七日整批的提前失效和两个页面的联动。"""
from datetime import datetime, timedelta, timezone

import pytest
from flask import Flask

from core.constants import DEFAULT_CITY_LABEL
from core.heat_inputs import LOCAL
from services import forecast_cards


POINT = '116.20,29.27'
NOON = datetime(2024, 2, 29, 12, 1, 2, 345600, tzinfo=LOCAL)


def iso(dt):
    return dt.astimezone(LOCAL).isoformat(timespec='milliseconds')


@pytest.fixture
def fixture_app():
    application = Flask(__name__)
    application.config.update(QWEATHER_CANONICAL_LOCATION=POINT, DEFAULT_LOCATION=POINT)
    with application.app_context():
        yield application


def batch(now, age=timedelta(hours=1)):
    stamp = (now-age).astimezone(timezone.utc).isoformat()
    meta = dict(source='QWeather', update_time=stamp, location=DEFAULT_CITY_LABEL, location_code=POINT)
    rows = [dict(date=(now.date()+timedelta(days=i)).isoformat(), update_time=stamp,
                 temperature_max=37 if i == 0 else 24, temperature_min=5, humidity=65,
                 temperature_mean=21 if i == 0 else 14.5, data_source='QWeather', is_mock=False)
            for i in range(7)]
    return rows, meta


def verify(monkeypatch, now, rows, meta):
    monkeypatch.setattr(forecast_cards, 'utcnow', lambda: now.astimezone(timezone.utc))
    return forecast_cards.verified_weather_week(rows, meta, now.date())


def test_midnight_and_last_hour_of_availability(fixture_app, monkeypatch):
    before = datetime(2024, 12, 31, 23, 58, tzinfo=LOCAL)
    rows, meta = batch(before)
    cards = verify(monkeypatch, before, rows, meta)
    assert len(cards) == 7
    assert cards[0]['heat'] and not cards[1]['heat']
    assert {d['checked_at'] for d in cards} == {iso(before)}
    assert {d['expires_at'] for d in cards} == {'2025-01-01T00:00:00.000+08:00'}
    assert not verify(monkeypatch, before + timedelta(minutes=2), rows, meta)
    # 供应商 12 小时界限若早于午夜，不能延长。
    age = timedelta(hours=11, minutes=59)
    rows, meta = batch(before, age)
    assert verify(monkeypatch, before, rows, meta)[0]['expires_at'] == iso(before + timedelta(minutes=1))
    assert not verify(monkeypatch, before + timedelta(minutes=1), rows, meta)


@pytest.mark.parametrize('ttl,age,remaining,expected', [
    (20, 13, 120, 7), (20, 13, 1, 1), (1440, 116, 90, 4), (120, 120, 10, None),
    (20, 4, 0, None), (20, -1, 20, None), (0, 0, 10, None), (None, 0, 10, None),
])
def test_cache_deadline_from_first_fetch(fixture_app, monkeypatch, ttl, age, remaining, expected):
    fixture_app.config['FORECAST_CACHE_TTL_MINUTES'] = ttl
    rows, meta = batch(NOON, timedelta(hours=3))
    meta.update(cache_fetched_at_utc=(NOON-timedelta(minutes=age)).astimezone(timezone.utc).isoformat(),
                cache_valid_until_utc=(NOON+timedelta(minutes=remaining)).astimezone(timezone.utc).isoformat())
    cards = verify(monkeypatch, NOON, rows, meta)
    if expected is None:
        assert cards == []
    else:
        end = NOON + timedelta(minutes=expected)
        assert len(cards) == 7 and {d['expires_at'] for d in cards} == {iso(end)}
        assert verify(monkeypatch, end, rows, meta) == []


@pytest.mark.parametrize('position', range(8))
def test_first_explicit_expiration_of_eight_wins(fixture_app, monkeypatch, position):
    rows, meta = batch(NOON)
    items = [meta, *rows]
    for item in items:
        item['expires_at'] = (NOON + timedelta(hours=2)).isoformat()
    end = NOON + timedelta(seconds=45)
    items[position]['expires_at'] = end.astimezone(timezone.utc).isoformat()
    cards = verify(monkeypatch, NOON, rows, meta)
    assert len(cards) == 7 and {d['expires_at'] for d in cards} == {iso(end)}
    assert not verify(monkeypatch, end, rows, meta)
    items[position]['expires_at'] = '2024-02-30T00:00:00+08:00'
    assert not verify(monkeypatch, NOON, rows, meta)


@pytest.mark.parametrize('invalid', ['116.4,39.9', '104,30', '116,29,1', False, '29,116'])
def test_wrong_county_config_even_when_provider_agrees(fixture_app, monkeypatch, invalid):
    fixture_app.config['QWEATHER_CANONICAL_LOCATION'] = invalid
    rows, meta = batch(NOON)
    meta['location_code'] = invalid
    assert not verify(monkeypatch, NOON, rows, meta)
    assert forecast_cards.load_weather_week(lambda *a, **kw: pytest.fail('错误配置不发请求'), NOON.date()) == ([], False)


def test_default_allowed_only_when_county_point_matches(fixture_app, monkeypatch):
    fixture_app.config['QWEATHER_CANONICAL_LOCATION'] = ''
    rows, meta = batch(NOON)
    assert len(verify(monkeypatch, NOON, rows, meta)) == 7
    meta['location_code'] = '116.21,29.27'
    assert not verify(monkeypatch, NOON, rows, meta)
    rows[0] = None
    meta['location_code'] = POINT
    assert not verify(monkeypatch, NOON, rows, meta)


def test_forecast_and_dashboard_share_one_guard(authenticated_client, monkeypatch):
    monkeypatch.setitem(authenticated_client.application.config, 'QWEATHER_CANONICAL_LOCATION', POINT)
    monkeypatch.setattr(forecast_cards, 'utcnow', lambda: NOON.astimezone(timezone.utc))
    rows, meta = batch(NOON)
    end = NOON + timedelta(minutes=2)
    rows[-1]['expires_at'] = end.isoformat()
    for owner in ('blueprints.tools', 'services.user.dashboard_service'):
        monkeypatch.setattr(owner + '.today_local', lambda: NOON.date())
        monkeypatch.setattr(owner + '.get_qweather_forecast_with_cache', lambda *a, **kw: (rows, False, meta))
    monkeypatch.setattr('services.user.dashboard_service.get_weather_with_cache', lambda *a, **kw: ({}, False))
    for path in ('/dashboard', '/forecast-7day'):
        response = authenticated_client.get(path)
        body = response.get_data(as_text=True)
        assert response.status_code == 200 and body.count('data-forecast-week ') == 1
        assert body.count('js/forecast-week-expiry.js?v=') == 1
        assert f'data-checked-at="{iso(NOON)}"' in body and f'data-expires-at="{iso(end)}"' in body
        panel = body.split('data-week-body hidden>', 1)[1].split('<noscript>', 1)
        assert '37° / 5°' in panel[0] and 'data-hour-reference' not in panel[0]
        archive = panel[1].split('</noscript>', 1)[0]
        assert '今天' not in archive and '明天' not in archive
        assert all(row['date'] in archive for row in rows)
        if path == '/forecast-7day':
            assert 'id="forecastChart"' in panel[0] and '家里可以先核对' in panel[0]
            assert body.index('data-hour-reference') < body.index('data-forecast-week ')

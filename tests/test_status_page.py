# -*- coding: utf-8 -*-
"""PRD-02 /status page, boundary copy, and anonymous nav contracts."""
from __future__ import annotations

import re
from unittest.mock import Mock

from core.status_content import (
    ENGLISH_SUMMARY,
    FORBIDDEN_TERMS,
    GITHUB_URL,
    NO_GO,
    ONE_LINE_ZH,
    PROTOTYPE,
    STAGES,
    UNVERIFIED,
    VERIFIED,
    get_version,
)


def _scrub_allowed_boundary_copy(html):
    """Remove required boundary sentences that legitimately mention forbidden stems."""
    cleaned = html
    for line in ENGLISH_SUMMARY:
        cleaned = cleaned.replace(line, '')
    return cleaned.replace(ONE_LINE_ZH, '')


def _assert_no_forbidden_terms(html):
    scrubbed = _scrub_allowed_boundary_copy(html)
    for term in FORBIDDEN_TERMS:
        assert term not in scrubbed, f'forbidden term {term!r} found in HTML'


def test_status_content_uses_allowed_stages_only():
    for bucket in (VERIFIED, PROTOTYPE, UNVERIFIED, NO_GO):
        for item in bucket:
            assert set(item) == {'label', 'note', 'stage'}
            assert item['stage'] in STAGES
            assert item['stage'] in {'basic', 'feasibility'}


def test_status_page_returns_200_with_english_lines_and_one_liner(client):
    response = client.get('/status')
    assert response.status_code == 200
    body = response.get_data(as_text=True)

    assert 'name="robots" content="index,follow"' in body
    for line in ENGLISH_SUMMARY:
        assert line in body
    assert ONE_LINE_ZH in body
    assert '仍是原型，未被采用（still a prototype, not adopted）' in body
    assert 'VERIFIED' in body
    assert 'PROTOTYPE' in body
    assert 'UNVERIFIED' in body
    assert 'NO-GO' in body
    assert GITHUB_URL in body
    assert '/transparency' in body
    assert '/transparency#privacy' in body
    _assert_no_forbidden_terms(body)


def test_home_html_contains_boundary_line_and_no_forbidden_terms(client):
    response = client.get('/')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert ONE_LINE_ZH in body
    _assert_no_forbidden_terms(body)


def test_anonymous_nav_has_four_primary_items_plus_research_dropdown(client):
    body = client.get('/').get_data(as_text=True)
    desktop = body.split('class="app-desktop-nav', 1)[1].split('id="appNavDrawer"', 1)[0]
    primaries = re.findall(r'data-nav-primary="([^"]+)"', desktop)
    assert primaries == ['today', 'action', 'cooling', 'status']
    assert '研究与方法（探索性）' in desktop
    assert 'data-nav-more-trigger="desktop"' in desktop
    assert 'id="research-methods"' in desktop
    assert 'data-nav-key="care"' not in desktop
    assert 'href="/risk"' in desktop
    assert 'href="/action"' in desktop
    assert 'href="/cooling"' in desktop
    assert 'href="/status"' in desktop


def test_get_version_falls_back_to_dev_when_git_unavailable(monkeypatch):
    import core.status_content as status_content

    def boom(*args, **kwargs):
        raise FileNotFoundError('git')

    monkeypatch.setattr(status_content.subprocess, 'run', boom)
    assert status_content.get_version() == 'dev'

    failed = Mock(returncode=1, stdout='', stderr='fatal')
    monkeypatch.setattr(status_content.subprocess, 'run', lambda *args, **kwargs: failed)
    assert status_content.get_version() == 'dev'


def test_public_and_analysis_pages_contain_no_forbidden_terms(app, client, authenticated_client, db_session, monkeypatch):
    from datetime import timedelta
    from core.db_models import Community
    from core.time_utils import today_local, utcnow

    app.config['FEATURE_HEAT_EXPOSURE_GIS'] = True
    comm = Community(name='都昌县', population=1200, elderly_ratio=0.22, chronic_disease_ratio=0.18)
    db_session.add(comm)
    db_session.commit()

    live_weather = {
        'temperature': 34.0,
        'temperature_max': 36.0,
        'temperature_min': 26.0,
        'humidity': 70.0,
        'pressure': 1005.0,
        'wind_speed': 2.5,
        'weather_condition': '晴',
        'data_source': 'QWeather',
        'observed_at': utcnow().isoformat(),
        'quality_version': 1,
        'is_mock': False,
        'pm25': 18.0,
        'aqi': 42.0,
        'air_quality_available': True,
    }
    start = today_local()
    qweather_days = [
        {
            'date': (start + timedelta(days=i)).isoformat(),
            'temperature_max': 33 + (i % 3),
            'temperature_min': 24 + (i % 2),
            'temperature_mean': 28.5,
            'humidity': 68.0,
            'wind_speed': 2.5,
            'condition': '多云',
            'sunrise': '05:25',
            'sunset': '19:08',
            'data_source': 'QWeather',
            'is_mock': False,
        }
        for i in range(7)
    ]

    monkeypatch.setattr('services.public_service.get_weather_with_cache', lambda _loc: (live_weather, False))
    monkeypatch.setattr('core.weather.get_weather_with_cache', lambda _loc: (live_weather, False))
    monkeypatch.setattr('blueprints.tools.get_weather_with_cache', lambda _loc: (live_weather, False))
    monkeypatch.setattr('blueprints.tools.get_qweather_forecast_with_cache', lambda _loc, days=7: (qweather_days[:days], False, {'source': 'QWeather'}))
    monkeypatch.setattr('services.user.community_service.get_weather_with_cache', lambda _loc: (live_weather, False))

    for path in ('/transparency', '/risk?location=都昌县'):
        resp = client.get(path)
        assert resp.status_code == 200
        _assert_no_forbidden_terms(resp.get_data(as_text=True))

    for path in ('/heat-exposure-gis', '/community-risk', '/forecast-7day'):
        resp = authenticated_client.get(path)
        assert resp.status_code == 200, f'{path} -> {resp.status_code} ({resp.headers.get("Location")})'
        _assert_no_forbidden_terms(resp.get_data(as_text=True))

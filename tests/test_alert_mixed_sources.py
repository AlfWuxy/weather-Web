"""用本地合成报文核对两版综合预警与逐时天气接口。"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.heat_inputs import LOCAL, parse_stamp
from core.weather_evidence import point_hash
from week_inputs import week


POINT = '116.20,29.27'
NOW = datetime(2026, 8, 27, 23, 10, tzinfo=LOCAL)
ISSUE = NOW - timedelta(minutes=2)
INTERNAL = 'private-field-fixture'
QW, OM = 'QWeather', 'Open-Meteo'
ALERTS = ('/api/alert/comprehensive', '/api/v1/alert/comprehensive')
HOURLY = ('/api/weather/nowcast', '/api/v1/weather/nowcast')


def _batch(source=QW, days=7):
    return week(source, at=ISSUE, start=NOW.date(), days=days)


def _current(source=QW, temperature=29, **changes):
    return {
        'temperature': temperature, 'temperature_unit': '°C', 'observed_at': NOW.isoformat(),
        'location': '都昌县', 'weather_point_hash': point_hash(POINT), 'data_source': source,
        'is_mock': False, 'weather_condition': '多云', 'grid_latitude': 29.27, 'grid_longitude': 116.20,
        'humidity': 50, 'wind_speed': 2, 'wind_speed_unit': 'm/s', 'pressure': 1005,
        'air_quality_available': False, 'raw_provider': INTERNAL, **changes,
    }


@pytest.fixture
def local(app, client, monkeypatch):
    from core import heat_inputs, weather
    from services import api_service, forecast_batches, forecast_service, warning_service, weather_service
    from services.weather_alerts import current_snapshot, project_alerts

    def blocked(*args, **kwargs):
        pytest.fail('合成测试禁止请求外部服务、推送或计算门诊估计')

    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=POINT)
    state = SimpleNamespace(client=client, now=NOW, end=NOW, current=None, batches={}, calls=[], timeline=None)
    monkeypatch.setattr('requests.sessions.Session.request', blocked)
    monkeypatch.setattr('services.push.wxpusher.send', blocked)
    monkeypatch.setattr(forecast_service.ForecastService, 'forecast_clinic_day', blocked)
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', blocked)
    for mod in (api_service, forecast_batches, heat_inputs, weather, weather_service):
        monkeypatch.setattr(mod, 'utcnow', lambda: state.now.astimezone(timezone.utc))
    for mod in (api_service, forecast_service):
        monkeypatch.setattr(mod, 'today_local', lambda: state.now.astimezone(LOCAL).date())

    def fetch(source):
        def read(location, days):
            assert location == '都昌县' and days == 7
            state.calls.append(source)
            rows, meta = state.batches.get(source, ([], {}))
            return rows, False, meta
        return read

    def snapshot(point):
        # 模拟前序计算或请求耗时，最终核验可能已过午夜或缓存到期。
        assert point == POINT
        state.now = state.end
        value = project_alerts({'metadata': {'zeroResult': True}, 'alerts': []})
        return current_snapshot(value, state.now, state.now, state.now + timedelta(minutes=10))

    def short(location, hours):
        state.calls.append((location, hours))
        return state.timeline

    monkeypatch.setattr(warning_service, 'get_warning_snapshot', snapshot)
    monkeypatch.setattr(api_service, 'get_weather_with_cache', lambda loc: (state.current, False))
    monkeypatch.setattr(api_service, 'get_qweather_forecast_with_cache', fetch(QW))
    monkeypatch.setattr(api_service, 'get_openmeteo_forecast_with_cache', fetch(OM))
    monkeypatch.setattr(api_service, 'get_weather_fetcher',
                        lambda: SimpleNamespace(get_short_term_nowcast=short))
    return state


@pytest.fixture
def alert(local, db_session):
    from core.db_models import User

    viewer = User(username='mixed-reference', role='user', community='都昌县', password_hash='unused')
    db_session.add(viewer)
    db_session.commit()
    with local.client.session_transaction() as session:
        session['_csrf_token'] = 'synthetic'
        session['_user_id'] = viewer.get_id()
        session['_fresh'] = True

    def post(path=ALERTS[1]):
        reply = local.client.post(path, json={'city': '都昌县'}, headers={'X-CSRF-Token': 'synthetic'})
        assert reply.status_code == 200 and reply.cache_control.private and reply.cache_control.no_store
        data = reply.get_json()
        assert data['success'] and data['official_snapshot']['status'] == 'empty'
        assert data['clinical_available'] is False and data['alert']['rr'] is None
        assert data['alert']['level'] is None and not data['top_risk_communities']
        assert INTERNAL not in str(data)
        return data

    local.post = post
    return local


@pytest.mark.parametrize('path', ALERTS)
@pytest.mark.parametrize('source', [QW, OM])
def test_verified_week_survives_outages_and_excludes_internal_fields(alert, path, source):
    rows, meta = alert.batches[source] = _batch(source)
    rows[2].update(debug=INTERNAL, visits={'note': INTERNAL}, profile=INTERNAL, aqi=500)
    meta['raw'] = INTERNAL
    before = deepcopy((rows, meta))
    reply = alert.post(path)
    assert reply['partial'] and reply['current_weather'] is None
    assert reply['estimate_status'] == 'weather_reference_only'
    assert alert.calls == ([QW] if source == QW else [QW, OM])
    summary = reply['forecast_summary']
    assert summary['source'] == source and summary['clinical_available'] is False
    assert summary['scope'] == 'weather_exposure' and len(summary['days']) == 7
    assert all(0 <= row['exposure_score'] <= 100 and 'visits' not in row for row in summary['days'])
    assert summary['days'][0]['low'] == 0 and summary['days'][1]['high'] == 35
    assert [n['code'] for n in summary['days'][2]['signals']] == ['rain']
    roles = summary['role_action_cards']
    assert set(roles) == {'resident', 'caregiver', 'doctor', 'community'}
    assert all(cards and all(card['action'] for card in cards) for cards in roles.values())
    assert reply['recommendations'] == [card['action'] for card in roles['resident']]
    action = reply['weather_actions']
    assert action['daily_range']['source'] == action['preparation_source'] == source
    assert action['daily_range']['time_kind'] == ('provider' if source == QW else 'retrieved')
    assert '明天' in action['preparation'] and '后天' in action['preparation']
    if source == OM:
        assert '更新于' not in action['preparation']
    assert (rows, meta) == before


@pytest.mark.parametrize('primary,backup', [(QW, OM), (OM, QW)])
def test_separate_provenance_for_simultaneous_observed_heat_and_forecast_cold(alert, primary, backup):
    alert.current = _current(primary, temperature=38, aqi=400, pm25=300, aqi_standard='cn-mee',
                             air_quality_available=True, air_observed_at=(NOW - timedelta(hours=5)).isoformat())
    alert.batches[backup] = _batch(backup)
    if backup == OM:
        alert.batches[QW] = _batch(QW, 3)
    reply = alert.post()
    assert not reply['partial']
    current = reply['current_weather']
    assert current['temperature'] == 38 and current['data_source'] == primary
    assert current['observed_at_kind'] == ('observation' if primary == QW else 'model_valid_time')
    assert not current['air_quality_available'] and current['aqi'] is current['pm25'] is None
    action = reply['weather_actions']
    assert action['signals'] == ['heat', 'cold']
    assert action['daily_range']['source'] == reply['forecast_summary']['source'] == backup
    assert action['source'] == 'mixed' and action['signal_sources'] == {'heat': [primary], 'cold': [backup]}


@pytest.mark.parametrize('fault', ['wrong_point', 'stale', 'unit', 'ensemble', 'future', 'mixed'])
def test_invalid_primary_falls_back_to_one_whole_product(alert, fault):
    rows, meta = alert.batches[QW] = _batch()
    if fault == 'wrong_point':
        meta['forecast_point_hash'] = point_hash('116.1,29.1')
    if fault == 'stale':
        rows[3]['is_stale'] = True
    if fault == 'unit':
        rows[2]['temperature_unit'] = '°F'
    if fault == 'ensemble':
        rows[4]['temperature_ensemble_p50'] = 23
    if fault == 'future':
        for item in [*rows, meta]:
            item['update_time'] = (NOW + timedelta(seconds=1)).isoformat()
    if fault == 'mixed':
        rows[-1]['data_source'] = OM
    alt, _ = alert.batches[OM] = _batch(OM)
    alt[0].update(temperature_min=7, temperature_mean=9.5)
    reply = alert.post()
    assert alert.calls == [QW, OM]
    assert reply['forecast_summary']['source'] == OM
    assert reply['weather_actions']['daily_range']['min'] == 7
    assert not reply['weather_actions']['signals']


@pytest.mark.parametrize('case', ['midnight', 'expiry'])
def test_recheck_at_delivery_retires_expired_fields_even_when_official_lookup_succeeds(alert, case):
    alert.end = (NOW + timedelta(minutes=50 if case == 'midnight' else 1))
    alert.current = _current(temperature=38)
    _, meta = alert.batches[QW] = _batch()
    if case == 'expiry':
        alert.current['expires_at'] = alert.end.isoformat()
        meta.update(fetched_at=NOW.isoformat(), expires_at=alert.end.isoformat())
    reply = alert.post()
    assert reply['partial'] and reply['current_weather'] is None
    assert not reply['weather_actions']['signals']
    assert reply['weather_actions']['daily_range'] is reply['weather_actions']['preparation'] is None
    assert not reply['forecast_summary'] and not reply['recommendations']


@pytest.mark.parametrize('path', ALERTS)
@pytest.mark.parametrize('offset', [0, -1, 1])
def test_same_source_daily_revision_or_conflict_does_not_mix_versions(alert, offset, path):
    stamp = ISSUE + timedelta(minutes=offset)
    alert.current = _current(temperature=29, temperature_min=20, temperature_max=36,
                             temperature_range_source='daily', temperature_estimated=False,
                             temperature_range_date=NOW.date().isoformat(), temperature_range_updated_at=stamp.isoformat())
    alert.batches[QW] = _batch()
    before = deepcopy(alert.batches[QW])
    reply = alert.post(path)
    assert alert.batches[QW] == before
    assert reply['current_weather']['temperature'] == 29
    assert 'temperature_max' not in reply['current_weather']
    action = reply['weather_actions']
    if offset == 0:
        assert action['range_conflict'] and action['daily_range'] is action['preparation'] is None
        assert not reply['forecast_summary'] and not reply['recommendations'] and not action['signals']
    else:
        assert not action['range_conflict']
        assert action['signals'] == (['heat'] if offset > 0 else ['cold'])
        assert parse_stamp(action['daily_range']['updated_at']) == max(ISSUE, stamp)
        summary = reply['forecast_summary']
        assert parse_stamp(summary['update_time']) == ISSUE and summary['days'][0]['low'] == 0
        assert action['range_revision']
        first, second, third = summary['days'][:3]
        cards = summary['role_action_cards']['resident']
        if offset > 0:
            assert reply['partial'] and summary['first_day_superseded']
            assert first['range_status'] == 'superseded' and not first['signals']
            assert first['exposure_score'] is second['exposure_score'] is summary['high_exposure_days'] is None
            assert first['level'] is second['level'] is None
            assert second['exposure_status'] == 'previous_day_superseded'
            assert 0 <= third['exposure_score'] <= 100
            assert [s['code'] for s in second['signals']] == ['heat']
            assert first['date'] not in summary['weather_attention_dates']
            assert second['date'] in summary['weather_attention_dates']
            assert all('08/27' not in card.get('period', '') for card in cards)
            assert any('08/28' in card.get('period', '') for card in cards)
            assert '保暖' not in str(reply['recommendations'])
            assert '炎热时段' in action['preparation'] and '气温变化较大' not in action['preparation']
        else:
            assert first['exposure_score'] is not None and second['exposure_score'] is not None
            assert first['date'] in summary['weather_attention_dates']
            assert '保暖' in str(reply['recommendations']) and '气温变化较大' in action['preparation']


@pytest.mark.parametrize('offset', [-1, 0, 1])
def test_equal_temperatures_retain_full_period_without_a_revision(alert, offset):
    stamp = ISSUE + timedelta(minutes=offset)
    alert.current = _current(temperature_min=0, temperature_max=12, temperature_range_source='daily',
                             temperature_estimated=False, temperature_range_date=NOW.date().isoformat(),
                             temperature_range_updated_at=stamp.isoformat())
    alert.batches[QW] = _batch()
    reply = alert.post()
    actions = reply['weather_actions']
    assert not actions['range_conflict'] and not actions['range_revision']
    assert parse_stamp(actions['daily_range']['updated_at']) == max(ISSUE, stamp)
    assert not reply['partial'] and all(r['exposure_score'] is not None for r in reply['forecast_summary']['days'])


@pytest.mark.parametrize('current,batch', [(QW, OM), (OM, QW), (OM, OM)])
def test_fetch_clock_does_not_prove_provider_revision(alert, current, batch):
    alert.current = _current(current, temperature_min=25, temperature_max=40, temperature_range_source='daily',
                             temperature_estimated=False, temperature_range_date=NOW.date().isoformat(),
                             temperature_range_time_kind='provider' if current == QW else 'retrieved',
                             temperature_range_updated_at=NOW.isoformat())
    alert.batches[batch] = _batch(batch)
    reply = alert.post()
    actions = reply['weather_actions']
    assert not actions['range_conflict'] and not actions['range_revision']
    assert actions['signals'] == ['cold']
    assert actions['daily_range']['source'] == batch and actions['daily_range']['max'] == 12
    assert reply['forecast_summary']['days'][0]['exposure_score'] is not None


@pytest.mark.parametrize('expires', ['new_batch', 'new_attached', 'tied'])
def test_consulting_official_alerts_never_brings_back_a_superseded_version(alert, expires):
    alert.end = NOW + timedelta(minutes=1)
    stamp = ISSUE + timedelta(minutes={'new_batch': -1, 'new_attached': 1, 'tied': 0}[expires])
    alert.current = _current(temperature=38, temperature_min=25, temperature_max=40, temperature_range_source='daily',
                             temperature_estimated=False, temperature_range_date=NOW.date().isoformat(),
                             temperature_range_updated_at=stamp.isoformat())
    _, meta = alert.batches[QW] = _batch()
    if expires == 'new_attached':
        alert.current['expires_at'] = alert.end.isoformat()
    else:
        meta.update(fetched_at=NOW.isoformat(), expires_at=alert.end.isoformat())
    reply = alert.post()
    actions = reply['weather_actions']
    assert actions['daily_range'] is None and reply['partial']
    if expires == 'new_attached':
        assert not actions['signals'] and reply['forecast_summary']['first_day_superseded']
        assert '气温变化较大' not in actions['preparation']
    else:
        assert actions['signals'] == ['heat'] and reply['current_weather']['temperature'] == 38
        assert not reply['forecast_summary'] and not actions['preparation']
        assert actions['range_conflict'] == (expires == 'tied')


def test_future_observation_and_daily_cannot_activate_while_waiting_for_official_check(alert):
    alert.end = NOW + timedelta(minutes=1)
    future = (NOW + timedelta(seconds=1)).isoformat()
    alert.current = _current(
        temperature=39, temperature_min=22, temperature_max=40, temperature_range_source='daily',
        temperature_estimated=False, temperature_range_date=NOW.date().isoformat(),
        temperature_range_updated_at=future, observed_at=future,
    )
    before = deepcopy(alert.current)
    alert.batches[QW] = _batch()
    reply = alert.post()
    assert before == alert.current
    assert reply['current_weather'] is None and reply['weather_actions']['signals'] == ['cold']
    assert not reply['weather_actions']['range_revision']


def _hourly(hours=6):
    """构造 23 时起的当地日序列。0 号位置的 100% 已过去，首个待出行时段应为 0%。"""
    from services.weather_service import WeatherService

    origin = NOW.replace(minute=0)
    times = [(origin + timedelta(hours=i)).strftime('%Y-%m-%dT%H:%M') for i in range(hours + 1)]
    payload = {
        'longitude': 116.22, 'latitude': 29.28, 'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
        'hourly_units': {'time': 'iso8601', 'temperature_2m': '°C', 'precipitation_probability': '%',
                         'precipitation': 'mm', 'weather_code': 'wmo code'},
        'hourly': {
            'time': times, 'temperature_2m': list(range(hours + 1)),
            'precipitation_probability': ([100] + [0, 40, 70, 39.99, 85, 0] * 4)[:hours + 1],
            'precipitation': [5] + [0] * hours, 'weather_code': [99] + [0] * hours,
        },
    }
    return WeatherService()._rain_timeline(payload, NOW, NOW, POINT, hours)


def _get(local, path=HOURLY[1], query=''):
    result = local.client.get(path + query)
    assert result.status_code == 200 and result.cache_control.no_store
    reply = result.get_json()
    assert reply['success'] and INTERNAL not in str(reply)
    assert parse_stamp(reply['served_at']) == local.now
    return reply['data']


@pytest.mark.parametrize('path', HOURLY)
def test_invalid_hour_or_ambiguous_location_never_contacts_provider(local, path):
    for raw in ('0', '25', '', '-1', '1e1', '1.0', '%206', '２', '2&hours=2'):
        reply = local.client.get(path + '?hours=' + raw)
        assert reply.status_code == 400 and reply.get_json()['error'] == 'invalid_hours'
    for raw in ('异地', '116.9,29.4', '都昌&location=都昌'):
        reply = local.client.get(path + '?location=' + raw)
        assert reply.status_code == 400 and reply.get_json()['error'] == 'location_out_of_scope'
    assert not local.calls


@pytest.mark.parametrize('path', HOURLY)
@pytest.mark.parametrize('hours', [1, 6, 24])
def test_hourly_projection_at_midnight_and_default_horizon(local, path, hours):
    local.timeline = _hourly(hours)
    out = _get(local, path, '?location=徐家湾' + (f'&hours={hours}' if hours != 6 else ''))
    assert local.calls == [('都昌县', hours)]
    assert out['available'] and out['product'] == 'hourly_forecast' and out['issued_at'] is None
    assert out['update_time_kind'] == 'retrieved' and parse_stamp(out['fetched_at']) == NOW
    assert len(out['timeline']) == out['replay']['total_frames'] == hours
    first = out['timeline'][0]
    assert first['temperature'] == first['precipitation_probability'] == first['precipitation_mm'] == 0
    assert parse_stamp(first['time']) == NOW.replace(minute=0)
    assert parse_stamp(first['end']) == NOW.replace(minute=0) + timedelta(hours=1)
    assert parse_stamp(out['timeline'][-1]['end']) == NOW.replace(minute=0) + timedelta(hours=hours)


def test_hourly_only_reprojects_verified_public_fields_and_rebuilds_windows(local):
    product = local.timeline = _hourly()
    product.update(peak={'source': INTERNAL}, private_record=INTERNAL, rain_windows=[INTERNAL],
                   rain_window=INTERNAL, replay={'note': INTERNAL}, rain_probability_threshold=1)
    product['timeline'][0].update(condition=INTERNAL, patient=INTERNAL, risk_level=INTERNAL)
    original = deepcopy(product)
    reply = _get(local)
    assert product == original
    rows = reply['timeline']
    assert reply['available'] and rows[0]['condition'] is None
    assert [row['risk_level'] for row in rows] == ['低', '中', '高', '低', '高', '低']
    assert reply['peak'] == rows[4] and reply['rain_probability_threshold'] == 40
    assert reply['rain_window'] == reply['rain_windows'][0]
    assert reply['rain_windows'] == [
        {'start_time': rows[1]['time'], 'end_time': rows[2]['end'], 'max_probability': 70},
        {'start_time': rows[4]['time'], 'end_time': rows[4]['end'], 'max_probability': 85},
    ]


@pytest.mark.parametrize('change', [
    {'source': QW}, {'data_source': QW}, {'is_demo': True}, {'is_mock': True}, {'is_stale': True},
    {'success': False}, {'location_code': '114.1,29.4'}, {'reference_code': 'zhouxi'},
    {'error': True}, {'product': 'current'}, {'update_time_kind': 'provider'}, {'timezone': 'UTC'},
    {'units': {'precipitation_probability': '%'}}, {'location': '其他县'}, {'grid_longitude': 113},
    {'weather_point_hash': point_hash('116.1,29.1')}, {'grid_latitude': None}, {'available': 1},
    {'issued_at': NOW.isoformat()}, {'started_at': (NOW + timedelta(seconds=1)).isoformat()},
    {'generated_at': (NOW - timedelta(seconds=1)).isoformat()}, {'fetched_at': NOW.replace(tzinfo=None).isoformat()},
    {'expires_at': (NOW + timedelta(minutes=30, seconds=1)).isoformat()},
])
def test_unverified_hourly_product_is_not_a_dry_forecast(local, change):
    product = local.timeline = _hourly()
    product.update(change)
    assert _get(local) == {'available': False, 'timeline': []}


@pytest.mark.parametrize('change', [
    {'source': QW}, {'is_mock': True}, {'is_stale': True}, {'time': NOW.isoformat()},
    {'success': False}, {'available': False}, {'location': '异地'},
    {'end': NOW.isoformat()}, {'condition_time': None}, {'precipitation_probability': None},
    {'precipitation_probability': True}, {'precipitation_probability': 101},
    {'precipitation_probability': float('nan')},
])
def test_damaged_hour_never_returns_a_default_zero(local, change):
    product = local.timeline = _hourly()
    product['timeline'][2].update(change)
    assert _get(local) == {'available': False, 'timeline': []}


def test_mismatched_horizon_and_expiry_equality_both_withhold_the_timeline(local):
    local.timeline = _hourly()
    assert _get(local, query='?hours=5') == {'available': False, 'timeline': []}
    local.now = parse_stamp(local.timeline['expires_at']) - timedelta(microseconds=1)
    assert _get(local)['available']
    local.now += timedelta(microseconds=1)
    assert _get(local) == {'available': False, 'timeline': []}


@pytest.mark.parametrize('target,changes', [
    ('row', {'error': True}), ('row', {'success': False}), ('row', {'location': '异地'}),
    ('row', {'reference_code': 'zhouxi'}), ('row', {'expires_at': (NOW - timedelta(seconds=1)).isoformat()}),
    ('meta', {'data_source': OM}), ('meta', {'success': False}), ('meta', {'location': '异地'}),
    ('meta', {'reference_code': 'zhouxi'}), ('meta', {'data_tier': 'unavailable'}),
    ('meta', {'temperature_unit': '°F'}),
])
def test_contradictions_in_metadata_or_daily_rows_reject_the_primary_even_with_a_valid_hash(alert, target, changes):
    rows, meta = alert.batches[QW] = _batch()
    (rows[0] if target == 'row' else meta).update(changes)
    alert.batches[OM] = _batch(OM)
    reply = alert.post()
    assert alert.calls == [QW, OM]
    assert reply['weather_actions']['daily_range']['source'] == reply['forecast_summary']['source'] == OM


@pytest.mark.parametrize('changes', [
    {'error': True}, {'success': False}, {'location_code': '115.12,29.29'}, {'reference_code': 'zhouxi'},
    {'weather_point_hash': point_hash('115.12,29.29')}, {'data_source': OM, 'grid_latitude': 27.21},
])
def test_contradictory_observation_cannot_add_heat_to_a_verified_cold_forecast(alert, changes):
    alert.current = _current(temperature=38, **changes)
    alert.batches[QW] = _batch()
    reply = alert.post()
    assert reply['current_weather'] is None and reply['partial']
    assert reply['weather_actions']['signals'] == ['cold']
    assert reply['forecast_summary']['scope'] == 'weather_exposure'


@pytest.mark.parametrize('enabled', [False, True])
def test_admin_history_separates_current_reference_from_historical_filters_and_respects_gis_flag(
    app, local, db_session, enabled,
):
    from core.db_models import User

    app.config['FEATURE_HEAT_EXPOSURE_GIS'] = enabled
    viewer = User(username='history-reference', role='admin', password_hash='unused')
    db_session.add(viewer)
    db_session.commit()
    with local.client.session_transaction() as session:
        session['_user_id'] = viewer.get_id()
        session['_fresh'] = True
    reply = local.client.get('/analysis/history?start_date=2026-08-01&end_date=2026-08-02&community=' + INTERNAL)
    assert reply.status_code == 200
    html = reply.get_data(as_text=True)
    panel = html.split('aria-labelledby="rainTitle"')[1].split('</section>')[0]
    assert '都昌县参考点' in panel and 'Open-Meteo' in panel and '独立于上方的历史筛选' in panel
    assert 'data-endpoint="/api/v1/weather/nowcast?hours=6"' in panel
    assert 'href="/trip-reference"' in panel and INTERNAL not in panel
    assert ('href="/heat-exposure-gis"' in panel) is enabled
    assert ('2020–2024' in panel) is enabled
    assert 'nowcast-history.js' in html and 'wf-hotspot' not in html and 'initLayerSwitcher' not in html
    assert 'loadHistoryNowcast' not in html and 'selectedCommunity' not in html
    assert not local.calls

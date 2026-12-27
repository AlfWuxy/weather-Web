"""整周用同一份内存合成汇总，分别验证计算中、接口返回前和显示时的边界。"""
from datetime import timedelta, timezone

import numpy as np
import pytest

from core import clinic_counts as counts
from services import clinic_projection as cp
from services import forecast_service as service
from services.forecast_cards import build_forecast_cards
from test_clinic_evidence import clock, pack, packet
from week_inputs import use_week, week

D = timedelta(days=1)
DAY = counts.START + 160 * D
DECISION = clock(DAY, counts.DECISION_HOUR)
MICRO = timedelta(microseconds=1)
END = clock(DAY + D, 0)


@pytest.fixture(scope='module')
def registry():
    # 同一随机序列给七个提前期。首日概率略低于 30%，显示到一位会恰好取整为 30.0%。
    packets = []
    for lead in range(7):
        value = packet(lead)
        rng = np.random.default_rng(4)
        for row in value['rows']:
            row['count'] = int(rng.poisson(4.55))
        packets.append(pack(value))
    return cp.ClinicRegistry(packets, point_sha256=cp.POINT_SHA256, delay=1)


@pytest.fixture
def serve(app, admin_client, monkeypatch, registry):
    app.config.update(CLINIC_PROJECTION_ENABLED=True, CLINIC_REPORT_DELAY=1, HEAT_HISTORY_ENABLED=False)
    monkeypatch.setitem(app.extensions, 'clinic_projection_v3', registry)
    monkeypatch.setattr('requests.sessions.Session.request', lambda *a, **k: pytest.fail('禁止联网'))
    now = [DECISION]
    for module in ('services.forecast_service', 'services.api_service', 'blueprints.tools'):
        monkeypatch.setattr(module + '.today_local', lambda: now[0].date())
    monkeypatch.setattr('services.forecast_batches.utcnow', lambda: now[0].astimezone(timezone.utc))
    monkeypatch.setattr(cp, 'utcnow', lambda: pytest.fail('整周复核不应逐日重读时钟'))

    def request(at, *, seconds=600, age=120, path='/api/v1/forecast/7day', page=False, extra=None, query=''):
        now[0] = at
        stamp = at - timedelta(seconds=age)
        days, meta = week(at=stamp, start=at.date())
        meta.update(fetched_at=stamp.isoformat(), expires_at=(at + timedelta(seconds=seconds)).isoformat())
        for module in ('services.api_service', 'blueprints.tools'):
            use_week(monkeypatch, days, meta, module=module)
        if page:
            return admin_client.get('/forecast-7day?review=clinic' + query)
        return admin_client.post(path + query, json={'mode': 'clinic_review', **(extra or {})},
                                 headers={'X-CSRF-Token': 'test-csrf-token'})

    return now, request


@pytest.mark.parametrize('path', ['/api/forecast/7day', '/api/v1/forecast/7day'])
def test_seven_registered_leads_use_one_verified_time(serve, monkeypatch, path):
    now, request = serve
    times = []
    forecast = cp.ClinicRegistry.forecast

    def advance(self, target, lead, *, as_of=None):
        times.append(as_of)
        now[0] += MICRO
        return forecast(self, target, lead, as_of=as_of)

    monkeypatch.setattr(cp.ClinicRegistry, 'forecast', advance)
    for start, expected, crossed in (
        (DECISION - 8 * MICRO, 0, False), (DECISION - MICRO, 0, True), (DECISION, 7, False),
    ):
        times.clear()
        response = request(start, path=path)
        assert response.status_code == 200 and response.cache_control.no_store
        assert times == [start] * 7
        summary, days = response.json['summary'], response.json['forecasts']
        assert summary['clinical_days'] == expected and summary['clinical_available'] is bool(expected)
        assert bool(summary.get('review_crossed')) is crossed
        assert (summary['total_expected_visits'] is None) is (expected == 0)
        assert summary['weather_available'] and len(days) == 7
        for i, row in enumerate(days):
            assert row['lead_day'] == i and row['risk_score'] is not None
            assert (row['probability_high_visits'] is not None) is bool(expected)
            if crossed:
                assert row['visits'] == cp.unavailable('review_clock_changed')
            if expected:
                assert row['visits']['decision'] == DECISION.isoformat()
                assert row['visits']['target'] == (DAY + i * D).isoformat()


@pytest.mark.parametrize('start,finish,age,keep_weather', [
    (DECISION - MICRO, DECISION, 120, True),
    (DECISION + MICRO, DECISION, 120, True),
    (DECISION, DECISION - MICRO, 120, True),
    (END - MICRO, END, 120, False),
    (DECISION, DECISION + timedelta(seconds=60), 120, False),
    (DECISION, DECISION + timedelta(seconds=1), 43199, False),
])
@pytest.mark.parametrize('where', ['before', 'during', 'after'])
def test_crossing_review_keeps_only_still_valid_weather(serve, monkeypatch, start, finish, age, keep_weather, where):
    now, request = serve
    if where == 'during':
        original = cp.ClinicRegistry.forecast

        def advance(*args, **kwargs):
            now[0] = finish
            return original(*args, **kwargs)

        monkeypatch.setattr(cp.ClinicRegistry, 'forecast', advance)
    else:
        original = service.ForecastService.generate_7day_forecast

        def advance(*args, **kwargs):
            if where == 'before':
                now[0] = finish
            result = original(*args, **kwargs)
            now[0] = finish
            return result

        monkeypatch.setattr(service.ForecastService, 'generate_7day_forecast', advance)
    response = request(start, seconds=60, age=age)
    page = request(start, page=True, seconds=60, age=age)
    assert page.status_code == 200 and '至少 6 人次的估计概率' not in page.text
    if not keep_weather:
        assert response.status_code == 503 and 'forecasts' not in response.json
        assert '暂时没有可核实' in page.text and 'data-deadline-ms' not in page.text
        return
    assert response.status_code == 200 and '本次查询跨过复核时刻' in page.text
    assert page.text.count('class="wp-track"') == 7
    rows, summary = response.json['forecasts'], response.json['summary']
    assert len(rows) == 7 and summary['weather_available'] and summary['review_crossed']
    assert not summary['clinical_available'] and summary['total_expected_visits'] is None
    assert all(row['visits'] == cp.unavailable('review_clock_changed') for row in rows)
    assert all(row['probability_high_visits'] is None for row in rows)


def test_withdrawing_registry_partway_withholds_earlier_results(serve, app, monkeypatch):
    _, request = serve
    original = cp.ClinicRegistry.forecast

    def withdraw(self, target, lead, *, as_of):
        value = original(self, target, lead, as_of=as_of)
        if lead == 3:
            app.extensions.pop('clinic_projection_v3')
        return value

    monkeypatch.setattr(cp.ClinicRegistry, 'forecast', withdraw)
    response = request(DECISION)
    assert response.status_code == 200 and response.json['summary']['weather_available']
    assert response.json['summary']['clinical_days'] == 0
    assert all(day['visits'] == cp.unavailable('review_context_changed') for day in response.json['forecasts'])


def test_cannot_supply_review_clock_or_replay(serve):
    _, request = serve
    for key in ('as_of', 'archive_clock', 'replay', 'verified_at', 'context'):
        assert request(DECISION, extra={key: DECISION.isoformat()}).status_code == 400
        assert request(DECISION, query='?' + key + '=test').status_code == 400
        page = request(DECISION, page=True, query='&' + key + '=test')
        assert page.status_code == 200 and '打开单一机构排班参考' in page.text
        assert '至少 6 人次的估计概率' not in page.text


def test_review_labels_preserve_both_sides_of_line(serve, monkeypatch):
    _, request = serve
    raw = request(DECISION).json['forecasts'][0]['visits']
    assert .2995 <= raw['p_ge_6'] < .30 and not raw['prepare']
    assert '至少 6 人次的估计概率 略低于 30%' in request(DECISION, page=True).text
    original = cp.ClinicRegistry.forecast

    def compare(*args, **kwargs):
        result = original(*args, **kwargs)
        p = [.29999, .30, .30001, .18, .65, .29, .30002][result['lead']]
        result['p_ge_6'] = p
        result['prepare'] = p >= .30
        ref = result['comparison_no_weather']
        ref['p_ge_6'] = p
        ref['prepare'] = result['prepare']
        return result

    monkeypatch.setattr(cp.ClinicRegistry, 'forecast', compare)
    body = request(DECISION, page=True).text
    for label in ('略低于 30%', '30.0%', '略高于 30%', '18.0%', '65.0%', '29.0%'):
        assert f'至少 6 人次的估计概率 {label}' in body
        assert f'不加天气时 {label}' in body


def test_cards_use_unrounded_weather_score_and_reject_invalid_raw_values():
    weather, _ = week(start=DAY)
    calculate = service.ForecastService()._composite_exposure_risk
    for score, tier, label in ((44.999, 'low', '低'), (45.001, 'mid', '中'),
                               (69.999, 'mid', '中'), (70.001, 'high', '高')):
        high = 28 + 11 * score / 73.75
        composite = calculate((20 + high) / 2, 20., None, temp_max=high)
        assert composite['level'] == label
        daily = dict(weather[0], temperature_min=20, temperature_max=high)
        health = dict(date=DAY.isoformat(), composite_exposure=composite)
        card = build_forecast_cards([daily], [health], DAY)[0]
        assert card['risk_level'] == tier and card['risk_score'] == round(score, 1)

    for raw in (None, True, float('nan'), -1, 1.2, .12):
        health['composite_exposure'] = dict(composite, H_t=raw)
        card = build_forecast_cards([daily], [health], DAY)[0]
        assert not card['risk_available'] and card['risk_level'] == 'unknown'
    # 旧版报文无 H_t 字段，以已知百分制档位作向后兼容。
    composite.pop('H_t')
    for score, expected in ((0, 'low'), (45, 'mid'), (70, 'high')):
        health['composite_exposure'] = dict(composite, final_score=score, score=score)
        assert build_forecast_cards([daily], [health], DAY)[0]['risk_level'] == expected


@pytest.mark.parametrize('path', ['/api/forecast/daily', '/api/v1/forecast/daily'])
@pytest.mark.parametrize('start,finish', [
    (END - MICRO, END),
    (DECISION - MICRO, DECISION),
    (DECISION + MICRO, DECISION),
    (DECISION, DECISION - MICRO),
])
def test_daily_review_rechecks_time_after_estimate(serve, monkeypatch, path, start, finish):
    now, request = serve
    original = cp.ClinicRegistry.forecast
    seen = []

    def change(self, target, lead, *, as_of=None):
        seen.append((target, lead, as_of))
        now[0] = finish
        return original(self, target, lead, as_of=as_of)

    monkeypatch.setattr(cp.ClinicRegistry, 'forecast', change)
    monkeypatch.setattr(cp, 'utcnow', lambda: now[0])
    for lead in (0, 6):
        result = request(start, path=path, extra={'lead': lead})
        assert result.status_code == 200 and result.cache_control.no_store
        assert not result.json['available']
        assert result.json['prediction'] == cp.unavailable('review_clock_changed')
        assert seen[-1] == (DAY + lead * D, lead, start)


def test_daily_review_takes_local_day_from_county_clock(serve, monkeypatch):
    _, request = serve
    path = '/api/v1/forecast/daily'
    monkeypatch.setattr('services.api_service.today_local', lambda: DAY - D)
    monkeypatch.setattr(cp, 'utcnow', lambda: DECISION - MICRO)
    assert not request(DECISION - MICRO, path=path).json['available']
    for lead in range(7):
        response = request(DECISION, path=path, extra={'lead': lead})
        assert response.json['available']
        assert response.json['prediction']['target'] == (DAY + lead * D).isoformat()
        assert response.json['prediction']['decision'] == DECISION.isoformat()
    for key in ('as_of', 'clock', 'review_clock', 'lead', 'archive_clock'):
        assert request(DECISION, path=path, query='?' + key + '=x').status_code == 400


def test_daily_review_withdraws_if_registry_changed(serve, monkeypatch, app):
    _, request = serve
    original = cp.ClinicRegistry.forecast

    def remove(*args, **kwargs):
        result = original(*args, **kwargs)
        app.extensions.pop('clinic_projection_v3')
        return result

    monkeypatch.setattr(cp.ClinicRegistry, 'forecast', remove)
    monkeypatch.setattr(cp, 'utcnow', lambda: DECISION)
    response = request(DECISION, path='/api/v1/forecast/daily')
    assert response.status_code == 200 and not response.json['available']
    assert response.json['prediction'] == cp.unavailable('review_context_changed')


@pytest.mark.parametrize('page', [False, True])
@pytest.mark.parametrize('offsets', [
    (-50, -20, 0, 15, -10),   # 首尾都在 07 时之前，内层曾跨线
    (10, 30, 40, 50, 20),     # 同一日同一时段，返回前回拨
    (10, 50, 40, 60, 70),     # 核对天气后、内层开始前回拨
    (10, 20, 30, 25, 40),     # 内层结束时回拨
    (10, -10, 30, 40, 50),    # 只在查询天气时回拨
])
def test_week_review_never_recovers_from_intermediate_reversal(serve, monkeypatch, page, offsets):
    _, request = serve
    stamps = [DECISION + timedelta(milliseconds=v) for v in offsets]
    ticks = iter(stamps)
    monkeypatch.setattr('services.forecast_batches.utcnow', lambda: next(ticks, stamps[-1]))
    response = request(stamps[0], page=page)
    assert response.status_code == 200 and response.cache_control.no_store
    assert list(ticks) == []
    if page:
        assert '本次查询跨过复核时刻' in response.text and response.text.count('class="wp-track"') == 7
        assert '至少 6 人次的估计概率' not in response.text
        return
    summary = response.json['summary']
    assert summary.get('review_crossed') and summary['weather_available']
    assert not summary['clinical_available'] and summary['total_expected_visits'] is None
    assert all(r['visits'] == cp.unavailable('review_clock_changed') and r['probability_high_visits'] is None
               for r in response.json['forecasts'])

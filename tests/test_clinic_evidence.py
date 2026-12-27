"""只在内存中构造封闭的合成日汇总，验证决策时钟、概率、版本、资格与缺测边界。"""
from copy import deepcopy
from datetime import datetime, time, timedelta
from hashlib import sha256
import itertools
import json
from math import isclose

import numpy as np
import pytest
from scipy.stats import poisson

from core import clinic_counts as model
from core.clinic_evaluation import Trial, frozen_threshold_report, threshold_report
from core.heat_inputs import LOCAL
from scripts.backtest_forecast import evaluate
from services import clinic_projection as cp
from services.forecast_service import ForecastService

D = timedelta(days=1)
T = model.START + 188 * D


def clock(day, hour=7):
    return datetime.combine(day, time(hour), LOCAL)


def packet(h=0, d=1, *, replay=False, n=200):
    days = []
    for i in range(n):
        day = model.START + i * D
        days.append(dict(
            date=day.isoformat(), source='legacy' if day < model.SWITCH else 'current',
            count=i % 7 + 1, reported_at=None if replay else clock(day + d*D).isoformat(),
            issued_at=clock(day - (h+1)*D, 20).isoformat(),
            received_at=None if replay else clock(day-h*D).isoformat(),
            valid_at=[clock(day, j).isoformat() for j in range(24)],
            temperature_c=[10 + ((i+j) % 16) for j in range(24)],
        ))
    return dict(version=model.VERSION, scope=cp.SCOPE, product=cp.PRODUCT, point_sha256=cp.POINT_SHA256,
                lead=h, delay=d, clock='simulation' if replay else 'received', rows=days)


def pack(payload):
    raw = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode()
    return raw, sha256(raw).hexdigest()


def checked(payload):
    return cp.Schedule.checked(*pack(payload), cp.POINT_SHA256)


@pytest.fixture(scope='module')
def base():
    return packet()


@pytest.mark.parametrize('lead,delay', itertools.product(range(7), [1, 3]))
def test_time_cutoff_matches_service_and_replay(lead, delay):
    now = clock(T - lead * D)
    payload = packet(lead, delay)
    record = checked(payload)
    a = record.forecast(T, as_of=now)
    assert a['clock'] == 'received' and a['status'] == 'review_only'
    assert a['cutoff'] == (T - (lead + delay) * D).isoformat()
    assert a['p_ge_6'] <= a['p_ge_5']
    assert a['q10'] <= a['q50'] <= a['q90']
    assert isclose(a['p_ge_6'], poisson.sf(5, a['raw_point_estimate']), abs_tol=1e-12)
    assert a['prepare'] is (a['p_ge_6'] >= model.DEFAULT_PROB)
    assert a['comparison_no_weather']['same_training_rows'] is True
    assert a['comparison_no_weather']['training_days'] == a['training_days']
    replay = checked(packet(lead, delay, replay=True))
    b = ForecastService().forecast_clinic_day(T, lead, replay=replay, as_of=now)
    assert b['clock'] == 'simulation' and b['status'] == 'research'
    for key in ('q10', 'q50', 'q90', 'point_estimate', 'p_ge_5', 'p_ge_6', 'prepare', 'training_days'):
        assert b[key] == a[key]
    assert evaluate(replay, T, T)[0].p_ge_6 == b['p_ge_6']
    # 将决策时刻之后的所有结果及目标日之后的天气更改，估计不得泄漏未来信息。
    for row in payload['rows']:
        if row['date'] > a['cutoff']:
            row['count'] = 8000
        if row['date'] > T.isoformat():
            row['temperature_c'] = [-45] * 24
    assert checked(payload).forecast(T, as_of=now) == a
    for bad in (now - timedelta(seconds=1), now + D, now.replace(tzinfo=None)):
        with pytest.raises(ValueError, match='decision_window'):
            record.forecast(T, as_of=bad)
    with pytest.raises(ValueError):
        evaluate(record, T, T)
    with pytest.raises(ValueError):
        cp.ClinicRegistry([pack(packet(lead, delay, replay=True))],
                          delay=delay, point_sha256=cp.POINT_SHA256)


@pytest.mark.parametrize('change', [
    {'count': True}, {'count': 1.5}, {'count': -1}, {'count': '3'}, {'count': None},
    {'reported_at': None}, {'reported_at': '2024-03-01T10:00:00+08:00'}, {'source': 'current'},
    {'temperature_c': [3.0] * 23}, {'temperature_c': [float('nan')] * 24},
    {'temperature_c': [False] * 24}, {'temperature_c': ['4'] * 24}, {'temperature_c': [100] * 24},
    {'temperature_c': None}, {'valid_at': []}, {'valid_at': ['2024-04-01T00:00:00+08:00'] * 24},
    {'date': '2024-04-02'}, {'issued_at': None}, {'received_at': None}, {'note': '不接受附加文本'},
])
def test_closed_archive_schema(base, change):
    payload = deepcopy(base)
    payload['rows'][0].update(change)
    with pytest.raises(ValueError):
        checked(payload)


def test_aggregate_integrity_clock_and_unexpected_keys(base):
    raw, checksum = pack(base)
    with pytest.raises(ValueError, match='archive_integrity'):
        cp.Schedule.checked(raw + b' ', checksum, cp.POINT_SHA256)
    mutated = b'{"clock":"simulation",' + raw[1:]
    with pytest.raises(ValueError):
        cp.Schedule.checked(mutated, sha256(mutated).hexdigest(), cp.POINT_SHA256)
    for change in ({'delay': 2}, {'lead': True}, {'lead': 7}, {'scope': 'county'}, {'extra': []},
                   {'clock': 'simulation'}, {'product': 'other'}, {'version': 'other'},
                   {'point_sha256': 'e'*64}):
        with pytest.raises(ValueError):
            checked(dict(base, **change))
    with pytest.raises(ValueError, match='weather_point'):
        cp.Schedule.checked(*pack(dict(base, point_sha256='e'*64)), 'e'*64)
    entries = deepcopy(base)
    entries['rows'][0]['valid_at'].reverse()
    with pytest.raises(ValueError, match='hour_clock'):
        checked(entries)


def test_late_run_excluded_but_invalid_structure_still_rejected(base):
    payload = deepcopy(base)
    row = payload['rows'][188]
    row['received_at'] = (clock(T) + timedelta(seconds=1)).isoformat()
    prediction = checked(payload).forecast(T, as_of=clock(T))
    assert prediction['status'] == 'unavailable'
    assert prediction['reason'] == 'recent_or_weather_gap'
    assert prediction['p_ge_6'] is None
    assert prediction['comparison_no_weather']['status'] == 'review_only'
    row['temperature_c'] = '拒绝自由文本'
    with pytest.raises(ValueError, match='day_hours'):
        checked(payload)


def test_late_count_does_not_become_zero_or_arrive_early(base):
    payload = deepcopy(base)
    payload['rows'][187]['reported_at'] = (clock(T) + timedelta(seconds=1)).isoformat()
    s = checked(payload)
    # 原始结局保留供稍后评分，七时当天不得见到，次日才可以见到。
    assert s.panel.counts[187] == payload["rows"][187]["count"]
    assert s.panel.visible_from[187] == 189
    payload['rows'][187].update(count=None, reported_at=None)
    assert s.forecast(T, as_of=clock(T)) == checked(payload).forecast(T, as_of=clock(T))


def test_unfit_day_preserved_in_calendar_and_outcome_denominator():
    payload = packet(replay=True)
    for r in payload['rows'][:188]:
        r['count'] = 0
    payload['rows'][188]['count'] = 8
    replay = checked(payload)
    assert replay.forecast(T, as_of=clock(T))['reason'] == 'no_positive_training_count'
    rows = evaluate(replay, T, T+D)
    assert len(rows) == 2 and rows[0].p_ge_6 is None
    m = threshold_report(rows)
    assert m['positives_without_prediction'] == 1 and m['known_positives'] >= 1


def test_registry_cross_lead_identity_checked_after_short_file():
    short, a, b = packet(0, n=150), packet(2), packet(4)
    kw = dict(point_sha256=cp.POINT_SHA256, delay=1)
    registry = cp.ClinicRegistry([pack(short), pack(a), pack(b)], **kw)
    assert registry.forecast(T, 3, as_of=clock(T-3*D))['reason'] == 'lead_missing'
    b['rows'][175]['count'] = 35
    with pytest.raises(ValueError, match='registry_mismatch'):
        cp.ClinicRegistry([pack(short), pack(a), pack(b)], **kw)
    with pytest.raises(ValueError):
        cp.ClinicRegistry([pack(a), pack(a)], **kw)


def test_clinic_review_routes_enforce_authentication_scope_and_clock(app, db_session, client, monkeypatch):
    from core.db_models import User
    from services import init_services
    from week_inputs import use_week, week

    # 固定回放短日历，避免机器运行时间改变测试。
    patch_date = lambda: T
    for module in ('services.api_service', 'services.forecast_service', 'blueprints.tools'):
        monkeypatch.setattr(module + '.today_local', patch_date)
    monkeypatch.setattr('services.clinic_projection.utcnow', lambda: clock(T))
    monkeypatch.setattr('services.forecast_batches.utcnow', lambda: clock(T))
    rows, meta = week(at=clock(T, 6), start=T)
    for module in ('services.api_service', 'blueprints.tools'):
        use_week(monkeypatch, rows, meta, module=module)
    admin = User(role='admin', username='review-fixture')
    member = User(role='user', username='member-fixture')
    for account in (admin, member):
        account.set_password('test-fixture')
    db_session.add_all([admin, member])
    db_session.commit()

    def login(who):
        from flask import g
        # db_session 夹具跨请求共用应用上下文，切账号后强制重新加载身份。
        g.pop('_login_user', None)
        with client.session_transaction() as sess:
            sess.clear()
            sess['_user_id'] = who.get_id()
            sess['_fresh'] = True
            sess['_csrf_token'] = 'review-clock'

    def post(which='daily', **extra):
        return client.post('/api/v1/forecast/' + which, json={'mode': 'clinic_review', **extra},
                           headers={'X-CSRF-Token': 'review-clock'})

    login(admin)
    assert post().status_code == 403
    app.config.update(CLINIC_PROJECTION_ENABLED=True, CLINIC_REPORT_DELAY=1)
    assert post().json['prediction']['reason'] == 'no_verified_registry'
    app.config['CLINIC_REVIEW_SNAPSHOTS'] = [pack(packet(h)) for h in (0, 1)]
    init_services(app)
    assert 'CLINIC_REVIEW_SNAPSHOTS' not in app.config
    with app.test_request_context():
        assert ForecastService().forecast_clinic_day(T, 0, replay=checked(packet(replay=True)),
                                                     as_of=clock(T))['reason'] == 'wrong_replay_scope'
    for args in ({'lead': True}, {'lead': 7}, {'temperature': 30}, {'lead': 1.5}, {'profile': 'extra'}):
        assert post(**args).status_code == 400
    first = post()
    assert first.status_code == 200 and first.cache_control.no_store and first.json['available']
    second = post(lead=1)
    assert second.json['prediction']['target'] == (T + D).isoformat()
    assert post(lead=3).json['prediction']['reason'] == 'lead_missing'
    assert post('7day', point='zhouxi').status_code == 400
    week_result = post('7day').json
    assert week_result['summary']['clinical_days'] == 2
    assert week_result['summary']['total_expected_visits'] is None
    assert week_result['forecasts'][0]['visits'] == first.json['prediction']
    assert 'count"' not in json.dumps(week_result)
    normal = client.get('/forecast-7day').get_data(as_text=True)
    assert '不加天气时' not in normal
    report = client.get('/forecast-7day?review=clinic').get_data(as_text=True)
    assert '不加天气时' in report and '至少 6 人次的估计概率' in report
    assert '暂无可核实的到报版本' in report
    login(member)
    assert post().status_code == 403 and post('7day').status_code == 403
    assert '机构负荷复核' not in client.get('/forecast-7day?review=clinic').get_data(as_text=True)
    assert cp.attach_review_registry(app, [pack(packet(replay=True))]) is False
    assert 'clinic_projection_v3' not in app.extensions


def test_frozen_threshold_recomputed_and_partial_identification_bounds_exact():
    outcomes = [(6, .16), (7, .3), (5, .14), (6, None), (None, .22), (None, .08), (None, None)]
    rows = [Trial(T + i*D, 0, 1, a, p, p) for i, (a, p) in enumerate(outcomes)]
    m = frozen_threshold_report(rows, event=6, candidate=.13, lower=.20, upper=.45)
    assert (m['candidate']['tp'], m['candidate']['fp']) == (2, 1)
    assert (m['frozen']['tp'], m['frozen']['fp']) == (1, 0)
    m = m['frozen']
    assert m['matched'] == 3 and m['known_positives'] == 3 and m['recall_all_known'] == 1/3
    # 穷举未知标签所有赋值，与解析分界交叉核对。
    options = []
    for bits in itertools.product([0, 6], repeat=3):
        y = [6, 7, 5, 6, *bits]
        action = [p is not None and p >= .20 for _, p in outcomes]
        tp = sum(yes and a >= 6 for yes, a in zip(action, y))
        options.append((tp / sum(action), tp / sum(a >= 6 for a in y)))
    for key, values in zip(('precision_bounds', 'recall_bounds'), zip(*options)):
        assert m[key] == [min(values), max(values)]
    for invalid in (rows + [rows[-1]], rows[::-1], rows[2:4]+rows[:1],
                    rows[:1] + [Trial(T+D, 1, 1, 0, 0, 0)], [Trial(T, 0, 3, 0, .3, .4)]):
        with pytest.raises(ValueError):
            threshold_report(invalid)


def test_spline_has_interior_gradient_and_linear_non_clamped_cold_tail():
    x = model.spline([12, 18, 21, -5, -10, -15])
    assert np.linalg.norm(x[0]-x[1]) > .1 and np.linalg.norm(x[1]-x[2]) > .1
    np.testing.assert_allclose(x[3] - x[4], x[4] - x[5], atol=1e-12)
    assert np.linalg.norm(x[3]-x[4]) > .2
    assert not model.KNOTS.flags.writeable


@pytest.mark.parametrize("lead,delay", itertools.product(range(7), (1, 3)))
def test_delayed_counts_join_later_fits_without_rewriting_an_earlier_window(lead, delay):
    target = 188
    chosen = target - lead - delay
    issue = clock(T - lead * D)
    packet_on_time = packet(lead, delay)
    late = deepcopy(packet_on_time)
    late["rows"][chosen]["reported_at"] = (issue + timedelta(microseconds=1)).isoformat()
    missing = deepcopy(late)
    missing["rows"][chosen].update(count=None, reported_at=None)
    a, b, c = [checked(p) for p in (packet_on_time, late, missing)]
    assert b.forecast(T, as_of=issue) == c.forecast(T, as_of=issue)
    assert b.forecast(T, as_of=issue)["training_days"] == a.forecast(T, as_of=issue)["training_days"] - 1
    assert b.forecast(T + D, as_of=issue + D)["training_days"] == a.forecast(T + D, as_of=issue + D)["training_days"]
    matrix = b.panel.matrix()
    trained = b.panel.training
    assert chosen not in trained(target, model.DEFAULT_DESIGN, matrix)
    assert chosen in trained(target + 1, model.DEFAULT_DESIGN, matrix)
    # 历史训练行的窗口仍然是当时的状态，不能随下一日的标签补齐。
    for name in ("recent", "separate_recent"):
        block = b.panel.blocks[name]
        np.testing.assert_array_equal(block[target], c.panel.blocks[name][target])
        np.testing.assert_array_equal(block[target + 1], a.panel.blocks[name][target + 1])
    # 早报也不能绕过预设的最短等待天数。
    early = packet(lead, delay)
    early["rows"][chosen]["reported_at"] = clock(model.START + (chosen + 1)*D, 0).isoformat()
    assert checked(early).forecast(T, as_of=issue) == a.forecast(T, as_of=issue)


def test_received_evaluation_uses_a_separate_final_outcome_clock(base):
    from scripts.calibrate_clinical_action_thresholds import compare

    data = deepcopy(base)
    when = clock(T + 8*D)
    data["rows"][188].update(count=8, reported_at=when.isoformat())
    schedule = checked(data)
    early = evaluate(schedule, T, T+D, clock="received", score_as_of=when - timedelta(seconds=1))
    later = evaluate(schedule, T, T+D, clock="received", score_as_of=when.isoformat())
    assert early[0].actual is None and later[0].actual == 8
    assert [t.p_ge_6 for t in early] == [t.p_ge_6 for t in later]
    assert early[0].p_ge_6 == schedule.forecast(T, as_of=clock(T))["p_ge_6"]
    assert compare(early)["clock"] == "received"
    assert compare(early)["current_rule"]["unknown_outcome"] == 1
    assert compare(later)["current_rule"]["unknown_outcome"] == 0
    with pytest.raises(ValueError, match="calendar_or_lead"):
        threshold_report([early[0], later[1]])
    with pytest.raises(ValueError, match="archive_clock_mismatch"):
        evaluate(schedule, T, T+D)
    for stamp in (None, "not-a-date", when.replace(tzinfo=None), clock(T+D), "9998-01-01T00:00:00Z"):
        with pytest.raises(ValueError, match="score_clock"):
            evaluate(schedule, T, T+D, clock="received", score_as_of=stamp)
    with pytest.raises(ValueError, match="simulation_has_no_receipts"):
        evaluate(checked(packet(replay=True)), T, T+D, score_as_of=when)
    assert ForecastService().forecast_clinic_day(
        T, 0, as_of=clock(T), replay=schedule
    )["reason"] == "wrong_replay_scope"


def test_registry_rejects_disagreeing_receipts_even_with_matching_counts(base):
    other = packet(1)
    other["rows"][187]["reported_at"] = (clock(T) - timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="registry_mismatch"):
        cp.ClinicRegistry([pack(base), pack(other)], point_sha256=cp.POINT_SHA256, delay=1)


def test_report_day_validation_and_unknown_outcome():
    count = np.arange(200, dtype=float)
    count[15] = np.nan
    received = count + 1
    indices = np.arange(200)[:, None] - np.arange(15) - 1
    def check(value):
        return model.prepare(model.START, count, np.zeros_like(indices), indices, np.zeros(200),
                             0, 1, report_days=value)
    panel = check(received)
    assert not panel.visible_from.flags.writeable
    assert panel.visible_from[15] >= len(count)
    for i, v in [(0, 0), (5, 5), (12, 13.5), (13, np.inf), (13, np.nan), (15, 16)]:
        days = received.copy()
        days[i] = v
        with pytest.raises(ValueError):
            check(days)


@pytest.mark.parametrize("at", [clock(T), clock(T) - D, datetime(2099, 1, 1, tzinfo=LOCAL)])
def test_score_summary_rejects_impossible_receipt_cutoffs(at):
    with pytest.raises(ValueError, match="score_clock"):
        threshold_report([Trial(T, 0, 1, 6, 0.8, 0.5, at)])

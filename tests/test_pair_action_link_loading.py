"""用合成配对检验整页链接的顺序、权限、有效期与事务边界。"""
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from itertools import chain, repeat
from urllib.parse import urlsplit

import pytest
from flask import template_rendered
from sqlalchemy import event

from core.db_models import DailyStatus, Pair, PairActionToken, User
from core.extensions import db
from core.security import hash_pair_token, hash_short_code
from core.time_utils import ensure_utc_aware, utcnow
from services import pairing
from services.user import caregiver_service


def _account(session, name):
    user = User(username=name, role='caregiver', password_hash='fixture')
    session.add(user)
    session.flush()
    return user


@pytest.fixture
def owner(client, db_session, monkeypatch):
    user = _account(db_session, '合成照护人')
    db_session.commit()
    with client.session_transaction() as session:
        session.update(_user_id=str(user.id), _fresh=True, _csrf_token='fixture-csrf')
    monkeypatch.setattr(caregiver_service, 'resolve_location', lambda label: {'location_code': ''})
    return user


def _pairs(session, owner, count):
    rows = []
    stamp = utcnow()
    for index in range(count):
        code = f'{owner.id:04}{index:04}'
        rows.append(Pair(caregiver_id=owner.id, community_code='合成地点', elder_code=f'e-{code}',
                         short_code=code, short_code_hash=hash_short_code(code), created_at=stamp))
    session.add_all(rows)
    session.commit()
    return rows


@contextmanager
def _token_queries(session, fail_at=None):
    counts = Counter()
    engine = session.get_bind()

    def count(conn, cursor, statement, parameters, context, executemany):
        if 'pair_action_tokens' in statement.lower():
            operation = statement.split(None, 1)[0].upper()
            counts[operation] += 1
            if (operation, counts[operation]) == fail_at:
                raise RuntimeError('合成数据库故障')

    event.listen(engine, 'before_cursor_execute', count)
    try:
        yield counts
    finally:
        event.remove(engine, 'before_cursor_execute', count)


def _page(client, path='/pairs'):
    rendered = []

    def capture(sender, template, context, **extra):
        cards = [(card['pair'].id, card['action_link']) for card in context['pair_cards']]
        rendered.append((cards, context['created_action_link']))

    with client.application.app_context(), template_rendered.connected_to(capture, client.application):
        assert client.get(path).status_code == 200
    return rendered.pop()


def test_ordered_cold_and_warm_pages_and_one_time_banner(client, db_session, owner):
    ids = [pair.id for pair in _pairs(db_session, owner, 21)]
    foreign = _pairs(db_session, _account(db_session, '其他照护人'), 1)[0]
    with _token_queries(db_session) as cold:
        cards, banner = _page(client)
    visible = list(reversed(ids[-20:]))
    assert [pid for pid, _ in cards] == visible and banner is None
    assert [rec.pair_id for rec in PairActionToken.query.order_by(PairActionToken.id)] == visible
    assert cold['SELECT'] <= 21 and cold['DELETE'] == cold['INSERT'] == cold['UPDATE'] == 20
    with _token_queries(db_session) as warm:
        assert _page(client, '/caregiver') == (cards, None)
    assert warm == {'SELECT': 1}

    for pair_id in (ids[-1], ids[0], foreign.id):
        with client.session_transaction() as session:
            session['created_pair_id'] = pair_id
        path = f'/pairs?created={pair_id}'
        same_cards, banner = _page(client, path)
        assert cards == same_cards and bool(banner) == (pair_id != foreign.id)
        if pair_id == ids[-1]:
            assert banner == cards[0][1]
        assert _page(client, path)[1] is None
    assert {rec.pair_id for rec in PairActionToken.query} == set(ids)


def test_collection_deduplicates_in_page_order_and_rechecks_ownership(app, db_session, owner, monkeypatch):
    first, moving, last, pending = _pairs(db_session, owner, 4)
    outsider = _account(db_session, '另一照护人')
    cold, warm = _pairs(db_session, outsider, 2)
    moving_id, outsider_id, pending_id = moving.id, outsider.id, pending.id
    with app.test_request_context():
        pairing.build_pair_action_link(warm)
        db_session.commit()
        read = pairing._owned_action_link_rows

        concurrent_link = None

        def change_after_initial_read(caregiver_id, ids, now):
            nonlocal concurrent_link
            rows = read(caregiver_id, ids, now)
            if len(ids) > 1:
                with app.app_context():
                    db.session.get(Pair, moving_id).caregiver_id = outsider_id
                    concurrent_link = pairing.build_pair_action_link(db.session.get(Pair, pending_id), external=False)
                    db.session.commit()
            return rows

        monkeypatch.setattr(pairing, '_owned_action_link_rows', change_after_initial_read)
        ids = [last.id, cold.id, moving_id, pending_id, last.id, warm.id, first.id, first.id]
        links = pairing.build_pair_action_links(owner.id, ids, external=False)
        assert list(links) == [last.id, pending_id, first.id] and links[pending_id] == concurrent_link
        assert len(set(links.values())) == 3 and all(url.startswith('/e/') for url in links.values())
        assert links[first.id] == pairing.build_pair_action_link(first, external=False)
        assert pairing.build_pair_action_links(owner.id, []) == {}
    issued = [rec.pair_id for rec in PairActionToken.query.order_by(PairActionToken.id)]
    assert issued == [warm.id, pending_id, last.id, first.id]


def _two_valid_links(pair, now):
    first = pairing.build_pair_action_link(pair, external=False)
    older = PairActionToken.query.filter_by(pair_id=pair.id).one()
    older.revoked_at = now
    second = pairing.build_pair_action_link(pair, external=False)
    older.revoked_at = None
    latest = PairActionToken.query.filter_by(pair_id=pair.id).order_by(PairActionToken.id.desc()).first()
    return first, second, latest


def test_collection_rechecks_expiry_and_latest_hash(app, db_session, owner, monkeypatch):
    at = utcnow()
    later = at + timedelta(microseconds=1)
    app.config['PAIR_ACTION_TOKEN_TTL_DAYS'] = 7
    first, second = _pairs(db_session, owner, 2)
    with app.test_request_context():
        older, cutoff, boundary = _two_valid_links(first, at)
        boundary.expires_at, boundary.used_at = at, at - timedelta(hours=1)
        other_older, other_latest, damaged = _two_valid_links(second, at)
        damaged.token_hash = hash_pair_token('合成不匹配')
        expired_hash = hash_pair_token('合成过期')
        db_session.add(PairActionToken(pair_id=second.id, token_hash=expired_hash, expires_at=at - timedelta(days=1)))
        db_session.commit()
        monkeypatch.setattr(pairing, 'utcnow', lambda: at)
        assert pairing.build_pair_action_links(owner.id, [first.id], external=False) == {first.id: cutoff}
        # 批读发生在截止瞬间，生成第一个 URL 时已经过期。
        times = chain([at], repeat(later))
        monkeypatch.setattr(pairing, 'utcnow', lambda: next(times))
        links = pairing.build_pair_action_links(owner.id, [first.id, second.id], external=False)
        assert links[first.id] == older and links[second.id] not in {other_older, other_latest}
    record = PairActionToken.query.filter_by(pair_id=second.id).order_by(PairActionToken.id.desc()).first()
    assert record.id > damaged.id and ensure_utc_aware(record.expires_at) == later + timedelta(days=7)
    assert PairActionToken.query.filter_by(token_hash=expired_hash).count() == 0


def test_revoked_link_is_rejected_and_the_next_page_returns_a_working_link(app, client, db_session, owner):
    pair = _pairs(db_session, owner, 1)[0]
    data = {'short_code': pair.short_code, 'csrf_token': 'fixture-csrf'}
    cards, _ = _page(client)
    old = urlsplit(dict(cards)[pair.id]).path
    with app.app_context():
        PairActionToken.query.filter_by(pair_id=pair.id).one().revoked_at = utcnow()
        db.session.commit()
    rejected = client.post(old + '/checkin', data=data)
    assert rejected.status_code == 302 and '/action' in rejected.location
    assert DailyStatus.query.count() == 0 and PairActionToken.query.one().used_at is None
    cards, _ = _page(client)
    new = urlsplit(dict(cards)[pair.id]).path
    assert new != old and client.post(new + '/checkin', data=data).status_code == 200
    with app.app_context():
        assert DailyStatus.query.filter_by(pair_id=pair.id).one().confirmed_at is not None


@pytest.mark.parametrize('failure', [('SELECT', 2), ('INSERT', 3)], ids=['batch-read', 'mid-issuance'])
def test_failure_rolls_back_banner_and_cards_then_retries(app, client, db_session, owner, failure):
    app.config['PAIR_LIST_PAGE_SIZE'] = 2
    banner, second, third = _pairs(db_session, owner, 3)
    with client.session_transaction() as session:
        session['created_pair_id'] = banner.id
    path = f'/pairs?created={banner.id}'
    # 让 Flask 正常写回 500 的会话，重试时不手工重置页面标记。
    app.config['PROPAGATE_EXCEPTIONS'] = False
    with _token_queries(db_session, fail_at=failure) as counts, app.app_context():
        assert client.get(path).status_code == 500
    assert counts['INSERT'] >= 1 and PairActionToken.query.count() == 0
    with client.session_transaction() as session:
        assert session.get('created_pair_id') == banner.id
    cards, created = _page(client, path)
    assert created and [pid for pid, _ in cards] == [third.id, second.id]
    assert _page(client, path) == (cards, None)
    assert [rec.pair_id for rec in PairActionToken.query.order_by(PairActionToken.id)] == [banner.id, third.id, second.id]

"""检查转发正文的入口、称呼与天气失效时间。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from core.security import hash_short_code
from services import family_reminders


def test_unverified_address_or_code_never_becomes_a_copyable_link(app, monkeypatch):
    monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', 'https://safe.example')
    with app.app_context():
        pair = SimpleNamespace(status='active', short_code='01234567',
                               short_code_hash=hash_short_code('01234567'))
        for url in ('https://foreign.example/e/a?short_code=01234567',
                    '/e/a?short_code=00000000', '/e/a?short_code=01234567&extra=1',
                    '/not-family?short_code=01234567', '/e/a?short_code=01234567#extra'):
            entry = family_reminders.family_entry(pair, url)
            assert not entry['link'] and entry['code'] == '01234567'
        pair.short_code_hash = None
        assert not family_reminders.family_entry(pair, '/e/a?short_code=01234567')['lines']


def test_reminder_avoids_unverified_names_and_health_information(app):
    with app.app_context():
        for relation, prefix in (('父亲', '爸，'), ('叔叔', '您今天'), ('', '您今天')):
            person = SimpleNamespace(name='不应外发的姓名', relation=relation)
            assert family_reminders.greeting(person).startswith(prefix)


def test_copy_window_respects_source_expiry_and_local_midnight(app, monkeypatch):
    with app.app_context():
        now = datetime(2026, 7, 8, 15, 40, tzinfo=timezone.utc)
        monkeypatch.setattr(family_reminders, 'utcnow', lambda: now)
        data = {'observed_at': (now - timedelta(minutes=5)).isoformat(), 'data_source': 'QWeather'}
        assert family_reminders.sharing_window(data)['label'] == '7月9日 00:00'
        deadline = now + timedelta(minutes=8, seconds=31)
        window = family_reminders.sharing_window({**data, 'expires_at': deadline.isoformat()})
        assert window['label'] == '7月8日 23:48'
        assert window['end_ms'] <= deadline.timestamp() * 1000
        for invalid in ({'is_mock': True}, {'is_demo': True}, {'observed_at': None},
                        {'observed_at': '2026-07-08'}, {'observed_at': 'bad'},
                        {'expires_at': 'invalid'}, {'expires_at': now.isoformat()},
                        {'observed_at': now - timedelta(hours=3)}, {'observed_at': now + timedelta(minutes=1)}):
            assert family_reminders.sharing_window({**data, **invalid}) is None

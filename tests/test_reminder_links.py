"""提醒地址不能从浏览器 Host 拼接，缺配置不能生成貌似可用的链接。"""
import pytest

from services.reminder_links import public_link


@pytest.mark.parametrize('base', [
    '', None, 'http://example.org', 'https://example.org:8443', 'https://example.org:99999',
    'https://user@example.org', 'https://example.org/path', 'https://example.org?foo=bar',
    'https://example.org#evil', 'https://[', 'https://example.org\\bad', 'https://example.org\n',
    'https://127.0.0.1', 'https://localhost', 'https://example..org',
])
def test_untrusted_reminder_base_rejected(app, monkeypatch, base):
    monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', base)
    with app.test_request_context(base_url='https://other.example/'):
        assert public_link('/action') == ''


def test_local_path_on_configured_site_only(app, monkeypatch):
    monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', 'https://safe.example/')
    with app.test_request_context(base_url='https://other.example/'):
        assert public_link('/action') == 'https://safe.example/action'
        for path in ('https://other.example/', '//other.example', '/\\evil', 'login', '/a\tb'):
            assert public_link(path) == ''

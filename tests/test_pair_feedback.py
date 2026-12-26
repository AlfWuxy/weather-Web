"""检查真实照护路由中的每张卡片都关联自己的原文和状态提示。"""
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urlsplit

import pytest


class _CardPage(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.buttons = []
        self.statuses = []
        self.messages = {}
        self.scripts = []
        self.details = None
        self.in_textarea = self.in_button = False
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'button':
            self.in_button = True
            if 'data-pair-id' in attrs:
                self.buttons.append(attrs)
        elif tag == 'details':
            self.details = attrs.get('id')
        elif tag == 'textarea' and self.details and 'readonly' in attrs:
            self.in_textarea = True
            self.messages[self.details] = ''
        elif not self.in_button and attrs.get('role') == 'status' and attrs.get('id'):
            self.statuses.append(attrs['id'])
        elif tag == 'script' and attrs.get('src'):
            self.scripts.append(urlsplit(attrs['src']).path)

    def handle_endtag(self, tag):
        if tag == 'button':
            self.in_button = False
        elif tag == 'textarea':
            self.in_textarea = False
        elif tag == 'details':
            self.details = None

    def handle_data(self, data):
        if self.in_textarea:
            self.messages[self.details] += data


@pytest.mark.parametrize('route', ['/pairs', '/caregiver'])
def test_cards_keep_their_own_multiline_text_and_status(client, db_session, monkeypatch, route):
    from core.db_models import User

    actor = User(username='pair-controls', role='caregiver', password_hash='unused')
    db_session.add(actor)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(actor.id)
        session['_fresh'] = True

    messages = {17: '第一张 < 仅供测试\n请查看行动链接', 29: '第二张 & 独立原文\n保留字面量 \\n'}
    cards = [{'pair': {'id': key, 'short_code': str(key)}, 'weather_available': key == 29,
              'reminder_message': message} for key, message in messages.items()]
    context = {'status_date': date(2026, 1, 1), 'pair_page': 1, 'pair_cards': cards}
    monkeypatch.setattr('services.user.caregiver_service._build_pair_management_context', lambda **_: context)
    response = client.get(route)
    assert response.status_code == 200
    page = _CardPage(response.get_data(as_text=True))
    assert page.scripts.count('/static/js/pair-feedback.js') == 1
    assert len(page.buttons) == 6
    statuses = [button.get('aria-describedby') for button in page.buttons]
    assert len(set(statuses)) == 6 and all(page.statuses.count(status) == 1 for status in statuses)
    copies = [button for button in page.buttons if 'copy-reminder' in button['class'].split()]
    assert len(copies) == 2
    for button in copies:
        assert page.messages[button['aria-controls']] == messages[int(button['data-pair-id'])]

"""解析照护配对卡片的按钮、状态、提醒原文及脚本。"""
from html.parser import HTMLParser
from urllib.parse import urlsplit


class PairCardPage(HTMLParser):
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

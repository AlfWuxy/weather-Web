"""核对照护图表实际渲染的页面标记、数据与本地资源加载顺序。"""
import json
from datetime import date
from html.parser import HTMLParser

import pytest
from flask import render_template


pytestmark = pytest.mark.usefixtures('db_session')


class _Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = {}
        self.scripts = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'id' in attrs:
            self.elements[attrs['id']] = attrs
        if tag == 'script' and 'src' in attrs:
            self.scripts.append(attrs['src'].partition('?')[0])


def _render(app, template, **context):
    with app.test_request_context():
        html = render_template(template, **context)
    page = _Page(html)
    vendor = '/static/vendor/chartjs/chart.umd.min.js'
    care = '/static/js/care-charts.js'
    assert page.scripts.count(vendor) == page.scripts.count(care) == 1
    assert page.scripts.index(vendor) < page.scripts.index(care)
    assert 'new Chart(' not in html
    return page


def _check_canvas(page, canvas_id, kind, empty_id, height):
    attrs = page.elements[canvas_id]
    assert attrs['data-care-chart'] == kind
    assert attrs['data-empty-state'] == empty_id
    assert attrs['height'] == str(height)
    assert 'hidden' in attrs
    assert 'hidden' not in page.elements[empty_id]
    return attrs


@pytest.mark.parametrize(('template', 'canvas_id', 'empty_id', 'height'), [
    ('action_checkin.html', 'recentRiskChart', 'recentRiskEmpty', 170),
    ('caregiver_pair_detail.html', 'caregiverRecentChart', 'recentChartEmpty', 160),
])
def test_recent_series_round_trips_in_canvas_data(app, template, canvas_id, empty_id, height):
    series = [{'date': '示例<日期> & "甲" / 乙\'丙', 'risk_value': 0, 'confirmed': 1}]
    page = _render(app, template, stage='respond', pair={'id': 1, 'short_code': 'sample'},
                   recent_series=series, community_snapshot={'total_people': 0})
    attrs = _check_canvas(page, canvas_id, 'trend', empty_id, height)
    assert json.loads(attrs['data-series']) == series


def test_lookup_page_has_no_recent_chart(app):
    page = _render(app, 'action_checkin.html', stage='lookup')
    assert 'recentRiskChart' not in page.elements


def test_community_coverage_uses_each_cards_counts(app):
    day = date(2025, 1, 2)
    rows = [
        {
            'community': {'name': name}, 'total_people': 0, 'risk_distribution': {},
            'rate_counts': {'confirmation': 0, 'escalation': 0, 'help': 0},
            'confirm_rate': 0, 'escalation_rate': 0, 'help_rate': 0,
            'risk_counts': risk, 'confirmed_counts': confirmed,
        }
        for name, risk, confirmed in [
            ('示例甲', {'低风险': 3}, {'低风险': 2}),
            ('示例乙', {'极高': 4}, {'极高': 1}),
        ]
    ]
    dashboard = _render(app, 'community_dashboard.html', snapshots=rows, status_date=day)
    for index, row in enumerate(rows, start=1):
        attrs = _check_canvas(dashboard, f'communityChart-{index}', 'coverage',
                              f'communityChartEmpty-{index}', 180)
        assert json.loads(attrs['data-risk']) == row['risk_counts']
        assert json.loads(attrs['data-confirmed']) == row['confirmed_counts']

    row = rows[1]
    detail = _render(app, 'community_detail.html', community=row['community'], snapshot=row,
                     status_date=day, risk_counts=row['risk_counts'], confirmed_counts=row['confirmed_counts'])
    attrs = _check_canvas(detail, 'communityDetailChart', 'coverage', 'communityDetailChartEmpty', 180)
    assert json.loads(attrs['data-risk']) == row['risk_counts']
    assert json.loads(attrs['data-confirmed']) == row['confirmed_counts']

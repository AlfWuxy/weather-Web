"""通过五个实际分析路由核对筛选字段、显示顺序及选中值。"""
from datetime import datetime, timezone
from html.parser import HTMLParser
from xml.etree.ElementTree import TreeBuilder

import pytest

from core.db_models import Community, MedicalRecord, WeatherAlert


class _AnalysisForm(HTMLParser):
    def __init__(self, path, html):
        super().__init__()
        self.path = path
        self.builder = None
        self.form = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form' and attrs.get('action') == self.path:
            self.builder = TreeBuilder()
        if self.builder is not None:
            self.builder.start(tag, attrs)
            if tag == 'input':
                self.builder.end(tag)

    def handle_endtag(self, tag):
        if self.builder is not None:
            self.builder.end(tag)
            if tag == 'form':
                self.form = self.builder.close()
                self.builder = None

    def handle_data(self, data):
        if self.builder is not None:
            self.builder.data(data)


_DATES = [('start_date', '开始日期', '2025-07-01'), ('end_date', '结束日期', '2025-07-07')]
_OBSERVED = datetime(2025, 7, 3, 9, tzinfo=timezone.utc)


def _post_filters(client, path, fields, button):
    data = {name: value for name, _, value in fields}
    data['csrf_token'] = 'test-csrf-token'
    response = client.post(path, data=data)
    assert response.status_code == 200
    form = _AnalysisForm(path, response.get_data(as_text=True)).form
    assert form is not None and form.get('method') == 'POST'
    assert form.find("input[@name='csrf_token']").get('value') == data['csrf_token']
    assert form.find('.//button').text == button

    columns = form.findall("div[@class='row g-3']/div")
    assert len(columns) == len(fields)
    controls = {}
    for column, (name, label, value) in zip(columns, fields):
        caption, control = column
        assert caption.tag == 'label' and caption.text == label
        assert control.get('name') == name
        if control.tag == 'select':
            assert [opt.get('value') for opt in control if 'selected' in opt.attrib] == [value]
        else:
            assert control.tag == 'input' and control.get('value') == value
        controls[name] = control
    return controls


def _options(control):
    return [(opt.get('value'), opt.text) for opt in control]


@pytest.mark.parametrize(('page', 'specific', 'button'), [
    ('heatmap', [('lag_window', '滞后窗口', '14'), ('binning', '分箱策略', 'quantile'),
                 ('min_days', '最小样本天数', '5')], '生成热力图'),
    ('lag', [('max_lag', '最大滞后', '21'), ('min_days', '最小样本天', '5')], '刷新分析'),
    ('community-compare', [('min_days', '最小样本天数', '5'), ('smoothing_alpha', '平滑 α', '8'),
                           ('top_n', '排序条数', '15')], '刷新分析'),
])
def test_exposure_filter_order_and_options(admin_client, db_session, page, specific, button):
    db_session.add_all([Community(name='示例社区'), MedicalRecord(
        visit_time=_OBSERVED, community='示例社区', disease_category='示例分类', age=40,
    )])
    db_session.commit()
    community = [('community', '社区', '示例社区')] if page != 'community-compare' else []
    population = [('disease', '疾病分类', '示例分类'), ('stratum', '人群分层', 'non_elderly')]
    controls = _post_filters(admin_client, f'/analysis/{page}', _DATES + community + population + specific, button)
    assert _options(controls['disease']) == [('', '全部'), ('示例分类', '示例分类')]
    if community:
        assert _options(controls['community']) == [('', '全部'), ('示例社区', '示例社区')]
    assert _options(controls['stratum']) == [
        ('all', '全人群'), ('elderly', '老年人(>=65)'), ('non_elderly', '非老年(<65)'),
        ('male', '男性'), ('female', '女性'),
    ]
    assert dict(_options(controls['min_days']))['5'] == ('5' if page == 'lag' else '5 天')


@pytest.mark.parametrize('page', ['heatmap', 'lag', 'community-compare'])
def test_service_stratum_labels_reach_each_form(admin_client, monkeypatch, page):
    labels = {'female': '示例 <group> & 女性', 'all': '示例全人群'}
    monkeypatch.setattr('blueprints.analysis_exposure._STRATA', labels)
    path = f'/analysis/{page}'
    response = admin_client.get(path, query_string={'stratum': 'female'})
    assert response.status_code == 200
    form = _AnalysisForm(path, response.get_data(as_text=True)).form
    control = form.find(".//select[@name='stratum']")
    assert _options(control) == list(labels.items())
    assert [opt.get('value') for opt in control if 'selected' in opt.attrib] == ['female']


@pytest.mark.parametrize('page', ['history', 'accuracy'])
def test_alert_filter_order_and_options(admin_client, db_session, page):
    db_session.add(WeatherAlert(alert_date=_OBSERVED, location='示例社区', alert_type='高温', alert_level='黄色'))
    db_session.commit()
    scope = [('location', '地点检索', '示例'), ('alert_type', '预警类型', '高温'), ('alert_level', '预警等级', '黄色')]
    outcome = [('outcome', '核验结果', 'false_alarm')] if page == 'history' else []
    verification = [('follow_days', '核验窗口(天)', '5'), ('threshold_q', '阈值分位', '0.85'),
                    ('min_days', '最小样本天', '14')]
    button = '刷新分析' if page == 'history' else '刷新统计'
    controls = _post_filters(admin_client, f'/alerts/{page}', _DATES + scope + outcome + verification, button)
    assert controls['location'].get('placeholder') == '支持模糊匹配'
    assert _options(controls['alert_type']) == [('', '全部'), ('高温', '高温')]
    assert _options(controls['alert_level']) == [('', '全部'), ('黄色', '黄色')]
    assert _options(controls['threshold_q']) == [
        ('0.75', 'P75'), ('0.8', 'P80'), ('0.85', 'P85'), ('0.9', 'P90'), ('0.95', 'P95'),
    ]
    if outcome:
        assert _options(controls['outcome']) == [
            ('all', '全部'), ('hit', '命中'), ('false_alarm', '空报'), ('insufficient', '样本不足'),
        ]

"""从实际社区表单读取字段和 CSRF，再提交到临时数据库。"""
from html.parser import HTMLParser

import pytest

from core.db_models import Community


_ADD = '/admin/community/add'
_LIST = '/admin/communities'
_NUMBERS = ('latitude', 'longitude', 'population', 'elderly_ratio', 'chronic_disease_ratio')


class _CommunityForm(HTMLParser):
    def __init__(self, client, path):
        super().__init__()
        self.path = path
        self.active = False
        self.fields = {}
        response = client.get(path)
        assert response.status_code == 200
        self.html = response.get_data(as_text=True)
        self.feed(self.html)
        assert set(self.fields) == {'csrf_token', 'name', 'location', *_NUMBERS}
        self.values = {name: field.get('value', '') for name, field in self.fields.items()}
        assert self.values['csrf_token']

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.active = attrs.get('action') == self.path
            if self.active:
                assert attrs['method'].lower() == 'post'
        elif tag == 'input' and self.active:
            self.fields[attrs['name']] = attrs

    def handle_endtag(self, tag):
        if tag == 'form':
            self.active = False


def _submitted(client, form, target, message, **changes):
    response = client.post(form.path, data=form.values | changes)
    assert response.status_code == 302 and response.location == target
    page = client.get(target)
    assert page.status_code == 200 and message in page.get_data(as_text=True)


@pytest.mark.parametrize('initial', [0, None], ids=['zero', 'missing'])
def test_unmodified_edit_round_trips_zero_and_missing_numbers(admin_client, db_session, initial):
    community = Community(name='合成社区', **dict.fromkeys(_NUMBERS, initial))
    db_session.add(community)
    db_session.commit()
    form = _CommunityForm(admin_client, f'/admin/community/{community.id}/edit')
    shown = tuple(float(form.values[key]) if form.values[key] else None for key in _NUMBERS)

    _submitted(admin_client, form, _LIST, '社区信息更新成功')
    db_session.refresh(community)
    saved = tuple(getattr(community, key) for key in _NUMBERS)
    # 历史空比例在页面为空，沿用已有提交规则回填 0；人口和坐标可以留空。
    assert (shown, saved) == ((initial,) * 5, (initial, initial, initial, 0, 0))


def test_add_edit_fields_precision_and_risk_recalculation(admin_client, db_session):
    add = _CommunityForm(admin_client, _ADD)
    assert [add.values[key] for key in _NUMBERS] == ['', '', '', '0', '0']
    assert add.fields['population']['min'] == '0'
    assert '保存社区' in add.html and '保存后系统将自动计算' in add.html
    _submitted(admin_client, add, _LIST, '社区添加成功', name='  合成甲  ', location='  合成地点  ',
               latitude='29.123456', longitude='-12.345678', population='230',
               elderly_ratio='0.40', chronic_disease_ratio='0.50')

    community = Community.query.filter_by(name='合成甲').one()
    assert (community.location, community.population) == ('合成地点', 230)
    assert (community.latitude, community.longitude) == (29.123456, -12.345678)
    assert (community.vulnerability_index, community.risk_level) == (42, '中')
    edit = _CommunityForm(admin_client, f'/admin/community/{community.id}/edit')
    assert edit.values['latitude'] == '29.123456' and edit.values['longitude'] == '-12.345678'
    assert 'min' not in edit.fields['population']
    assert '保存更改' in edit.html and '保存后系统将自动重新计算' in edit.html
    for form in (add, edit):
        assert 'required' in form.fields['name']
        for key in ('latitude', 'longitude'):
            assert form.fields[key]['step'] == '0.000001'
        for key in ('elderly_ratio', 'chronic_disease_ratio'):
            assert [form.fields[key][attr] for attr in ('step', 'min', 'max')] == ['0.01', '0', '1']

    _submitted(admin_client, edit, _LIST, '社区信息更新成功', name='  合成乙  ',
               elderly_ratio='0.80', chronic_disease_ratio='0.75')
    db_session.refresh(community)
    assert (community.name, community.elderly_ratio, community.chronic_disease_ratio) == ('合成乙', 0.8, 0.75)
    assert (community.vulnerability_index, community.risk_level) == (62.75, '高')


@pytest.mark.parametrize('editing', [False, True], ids=['add', 'edit'])
def test_names_csrf_and_invalid_numbers(admin_client, db_session, editing):
    existing = Community(name='合成甲', location='原地址', population=17)
    db_session.add_all([existing, Community(name='已经使用的名称')])
    db_session.commit()
    path = f'/admin/community/{existing.id}/edit' if editing else _ADD
    form = _CommunityForm(admin_client, path)
    assert admin_client.post(path, data={'name': '缺少令牌'}).status_code == 400
    for name, message in [('  ', '社区名称不能为空'), (' 已经使用的名称 ', '社区名称已存在')]:
        _submitted(admin_client, form, path, message, name=name, location='错误改写', population='0')
    db_session.refresh(existing)
    assert (existing.name, existing.location, existing.population) == ('合成甲', '原地址', 17)
    assert Community.query.count() == 2

    name = existing.name if editing else '合成乙'
    _submitted(admin_client, form, _LIST, '社区信息更新成功' if editing else '社区添加成功',
               name=name, **dict.fromkeys(_NUMBERS, '无效数字'))
    saved = Community.query.filter_by(name=name).one()
    assert tuple(getattr(saved, key) for key in _NUMBERS) == (None, None, None, 0, 0)
    assert Community.query.count() == (2 if editing else 3)


def test_missing_community_stays_404(admin_client):
    missing = '/admin/community/9001/edit'
    form = _CommunityForm(admin_client, _ADD)
    assert admin_client.get(missing).status_code == 404
    assert admin_client.post(missing, data=form.values | {'name': '合成乙'}).status_code == 404

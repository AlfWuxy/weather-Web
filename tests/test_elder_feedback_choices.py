"""短码和专属链接共用的事后记录边界。"""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from werkzeug.datastructures import MultiDict

from core.action_codes import DEBRIEF_OPTIONS, debrief_answers, visible_debrief


def test_fixed_choices_only():
    for name, allowed in DEBRIEF_OPTIONS.items():
        for value in allowed:
            assert debrief_answers(MultiDict({name: value}), {})[name] == value
        for bad in ('不在选项中', allowed[0] + ' ', ' ' + allowed[0]):
            assert debrief_answers(MultiDict({name: bad}), {}) is None
        repeated = MultiDict([(name, allowed[0]), (name, allowed[0])])
        assert debrief_answers(repeated, {}) is None
    assert debrief_answers(MultiDict({'question_1': '', 'debrief_optin': '1'}), {}) is None
    for extra in ({'note': '不接受其他字段'}, {'debrief_optin': 'yes'}):
        assert debrief_answers(MultiDict({'question_1': '完成', **extra}), {}) is None
    assert debrief_answers(MultiDict({'question_1': '完成'}), {'attachment': object()}) is None
    assert debrief_answers(MultiDict([('question_1', '完成'), ('debrief_optin', '1'),
                                      ('debrief_optin', '0')]), {}) is None


@pytest.mark.parametrize('name', DEBRIEF_OPTIONS)
def test_unverified_historical_text_is_never_shown(name):
    day = date(2026, 7, 12)
    row = SimpleNamespace(pair_id=5, date=day, question_1='完成', difficulty='没有人手')
    status = SimpleNamespace(pair_id=5, status_date=day, debrief_optin=True)
    assert visible_debrief(row, status) == {
        'question_1': '完成', 'question_2': None, 'question_3': None, 'difficulty': '没有人手',
    }
    setattr(row, name, '旧版未核实文字')
    assert visible_debrief(row, status) is None
    assert getattr(row, name) == '旧版未核实文字'


def test_only_linked_same_day_explicitly_shared_answers_are_visible():
    day = date(2026, 7, 12)
    row = SimpleNamespace(pair_id=5, date=day, question_1='完成')
    status = SimpleNamespace(pair_id=5, status_date=day, debrief_optin=True)
    assert visible_debrief(None, status) is None
    assert visible_debrief(row, None) is None
    for optin in (False, None, '1', 1):
        status.debrief_optin = optin
        assert visible_debrief(row, status) is None
    status.debrief_optin = True
    status.status_date += timedelta(days=1)
    assert visible_debrief(row, status) is None
    status.status_date = day
    for pair_id in (6, None):
        row.pair_id = pair_id
        assert visible_debrief(row, status) is None

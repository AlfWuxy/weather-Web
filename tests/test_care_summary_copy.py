"""当天的确认、求助、转交分别解释，不能把转交阶段当作有人接手。"""
from services.care_activity import _contact_summary as describe


def test_contact_counts_remain_distinct():
    assert describe(0, 0, 0, 0) == '当天没有有效照护关系。'
    assert describe(2, 1, 0, 0) == '还有 1 组没有提交确认。'
    assert describe(2, 2, 0, 0) == '各组都提交了确认。'
    assert describe(2, 0, 1, 0) == '1 组有求助记录。请先核对联系情况。'
    assert describe(2, 1, 0, 1) == '1 组标为需要跟进。请先核对联系情况。'
    assert describe(2, 2, 2, 1) == '2 组有求助记录。1 组标为需要跟进。请先核对联系情况。'

"""当天的确认、求助、转交分别解释，不能把转交阶段当作有人接手。"""
from services.community_daily_service import outreach_summary as describe


def test_contact_counts_remain_distinct():
    assert describe(0, 0, 0, 0) == '当天没有可统计的家庭。'
    assert describe(2, 1, 0, 0) == '还有 1 户未确认做过至少一项。'
    assert describe(2, 2, 0, 0) == '每户都确认做过至少一项。'
    assert describe(2, 0, 1, 0) == '1 户有求助记录。请先核对联系情况。'
    assert describe(2, 1, 0, 1) == '1 户标为需要跟进。请先核对联系情况。'
    assert describe(2, 2, 2, 1) == '2 户有求助记录。1 户标为需要跟进。请先核对联系情况。'

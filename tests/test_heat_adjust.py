from services.care_guidance import personal_heat_levels
from services.heat_action_service import heat_level_from_score


def test_personal_adjustment_preserves_browser_fractions_and_official_levels():
    assert personal_heat_levels(None) == {}
    assert [heat_level_from_score(x) for x in (34.9, 35, 54.9, 55, 74.9, 75)] == [
        'low', 'medium', 'medium', 'high', 'high', 'extreme',
    ]
    # 浏览器历史计算使用归一化小数，在 45 分的精确边界也保持一致。
    assert personal_heat_levels({'risk_score': 45}) == {-0.1: '中风险', 0: '中风险', 0.1: '中风险'}
    assert personal_heat_levels({'risk_score': 45.1})[-0.1] == '高风险'

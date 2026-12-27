"""只核对生成文本，不连接推送渠道。"""

import pytest

from services.push.dispatch import _render_push_content


def _content(warning=None, threshold=None):
    return _render_push_content(
        display_name="都昌县",
        elder_names=["示例姓名"],
        location_query="示例门牌",
        warning=warning,
        threshold_desc=threshold,
    )[1]


def test_warning_shows_beijing_time_without_unnecessary_personal_data():
    content = _content({
        "type": "高温", "level": "Orange",
        "start_time": "2026-07-08T01:05:00Z",
        "end_time": "2026-07-08T15:30:00+08:00",
    })
    assert "请把下面的天气提醒转告家里的老人。" in content
    assert "官方预警：高温橙色" in content
    assert "预警有效期 7月8日 09:05 至 7月8日 15:30（北京时间）" in content
    assert "和风天气（QWeather）" in content
    assert "示例姓名" not in content and "示例门牌" not in content


def test_warning_across_years_keeps_both_years():
    content = _content({"start_time": "2026-12-31T23:45", "end_time": "2027-01-01T03:00"})
    assert "2026年12月31日 23:45 至 2027年1月1日 03:00" in content


@pytest.mark.parametrize("override", [
    {"start_time": None}, {"start_time": "2026-07-08"}, {"end_time": "无效"},
    {"end_time": "2026-07-08T07:00"}, {"raw": {"pubTime": "2026-07-08T09:00"}},
])
def test_no_invented_warning_window(override):
    content = _content({"start_time": "2026-07-08T09:00", "end_time": "2026-07-08T21:00", **override})
    assert "预警有效期" not in content


def test_threshold_reminder_is_distinct_from_official_warning():
    content = _content(threshold="预计最高气温 36°C")
    assert "站内气温提醒：预计最高气温 36°C" in content
    assert "官方预警：" not in content
    assert "阈值触发" not in content

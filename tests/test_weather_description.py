"""家庭天气说明和相关页面文案。仅使用本地请求替身与隔离测试库。"""

from html.parser import HTMLParser
from importlib.util import find_spec
import re

import pytest

from core.time_utils import today_local, utcnow
from forecast_week_cases import weather_week


# 兼容尚未包含状态页模块的分支。在有共享词表的版本中同步使用共享约束。
if find_spec("core.status_content") is not None:
    from core.status_content import FORBIDDEN_TERMS
else:
    FORBIDDEN_TERMS = (
        "Cornell", "users", "deployed", "adopted", "launched",
        "已保护", "已覆盖", "41.4k", "stars",
    )


class ReaderText(HTMLParser):
    """只读正文和读屏提示，跳过样式名、程序源码和未展示的脚本数据。"""

    def __init__(self):
        super().__init__()
        self.skip = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip = True
        elif not self.skip:
            for key, value in attrs:
                if value and key in ("aria-label", "alt", "title", "placeholder"):
                    self.parts.append(value)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = False

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _description(response):
    assert response.status_code == 200
    parser = ReaderText()
    parser.feed(response.get_data(as_text=True))
    parser.close()
    words = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
    for term in FORBIDDEN_TERMS:
        assert term.casefold() not in words.casefold()
    return words


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def block(*_args, **_kwargs):
        pytest.fail("页面文案测试不得请求外部服务")

    monkeypatch.setattr("requests.sessions.Session.request", block)


def test_description_distinguishes_forecast_assessment_and_record(client):
    words = _description(client.get("/transparency"))
    for statement in (
        "没有评分不能理解为风险低", "今天的空气观测不代表未来七天",
        "家庭七日页只列天气", "直接显示求助提示", "高温已触发、空气质量待核实",
        "不能确认家人已看到", "单凭这些记录无法判断健康状况是否改善",
        "召回率", "精确率", "结果未知的日子应单列",
        "七日天气页不提供门诊人数或超出接诊能力的概率",
    ):
        assert statement in words
    for retired in (
        "个人、慢病和 7 天评分", "页面因此显示", "当前 production RR profile",
        "历史模型数据覆盖", "模型元数据记录准确率", "默认 AQI 50",
        "历史阈值不可用时概率退回", "社区 VI 缺失时使用 45 分代理",
        "训练准确率约 65.3%", "由天气增加的社区门诊量",
    ):
        assert retired not in words


@pytest.mark.parametrize("available", [True, False])
def test_public_risk_keeps_confirmed_heat_visible(client, monkeypatch, available):
    stamp = utcnow().isoformat()
    data = {
        "observed_at": stamp, "temperature_range_source": "daily",
        "temperature_range_updated_at": stamp, "temperature_range_date": today_local().isoformat(),
        "temperature": 29, "humidity": 60 if available else None, "temperature_max": 39,
        "temperature_min": 25, "data_source": "QWeather", "is_mock": False,
    }
    monkeypatch.setattr("services.public_service.get_weather_with_cache", lambda _: (data, False))
    monkeypatch.setattr("services.public_service.verified_heat_window", lambda *_: 1)
    words = _description(client.get("/risk"))
    assert "今日预报最高 39°C" in words
    assert ("风险等级暂不显示" in words) is (not available)


@pytest.mark.parametrize("available", [True, False])
def test_forecast_has_no_personal_or_visit_prediction(authenticated_client, monkeypatch, available):
    def forecast(*_args, **_kwargs):
        return weather_week() if available else ([], False, {})

    monkeypatch.setattr("blueprints.tools.get_qweather_forecast_with_cache", forecast)
    words = _description(authenticated_client.get("/forecast-7day"))
    assert "都昌县参考点" in words
    assert ("高温参考" in words and "低温参考" in words) is available
    assert ("这批预报尚未核实" in words) is (not available)
    assert "暂不显示健康评分、就诊量和概率" in words
    assert not any(label in words for label in ("门诊高负荷概率", "复合暴露评分", "默认 AQI"))


@pytest.mark.parametrize(("url", "marker"), [
    ("/community-risk", "社区风险与行动地图"),
    ("/heat-exposure-gis?ui=workbench", "热风险工作台"),
    ("/heat-exposure-gis?ui=legacy", "都昌县 1 km 网格级热暴露 GIS"),
])
def test_map_descriptions_in_authorized_views(app, admin_client, url, marker):
    app.config["FEATURE_HEAT_EXPOSURE_GIS"] = True
    assert marker in _description(admin_client.get(url))

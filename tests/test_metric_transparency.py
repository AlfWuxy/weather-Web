# -*- coding: utf-8 -*-
"""指标解释目录、页面入口和交互资源的回归测试。"""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_metric_catalog_is_complete_and_has_unique_anchors():
    from core.metric_explanations import (
        METRIC_EXPLANATION_GROUPS,
        METRIC_EXPLANATIONS,
    )

    required_fields = {
        'anchor',
        'title',
        'summary',
        'formula',
        'variables',
        'thresholds',
        'method',
        'window',
        'missing',
        'limitations',
        'source_file',
    }
    grouped_keys = [
        key
        for group in METRIC_EXPLANATION_GROUPS
        for key in group['keys']
    ]

    assert set(grouped_keys) == set(METRIC_EXPLANATIONS)
    assert len(grouped_keys) == len(set(grouped_keys))
    anchors = [metric['anchor'] for metric in METRIC_EXPLANATIONS.values()]
    assert len(anchors) == len(set(anchors))
    for metric in METRIC_EXPLANATIONS.values():
        assert required_fields <= set(metric)
        assert metric['formula']
        assert metric['limitations']
        for source in metric['source_file'].split('; '):
            path = ROOT / source
            assert not Path(source).is_absolute() and path.resolve().is_relative_to(ROOT), source
            assert path.is_file(), source


def test_transparency_page_renders_formula_index(client):
    response = client.get('/transparency')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '每一个风险数字都应该能被解释' in body
    assert 'Score = 100 × [0.50×HI_norm + 0.30×Night_norm + 0.20×Streak_norm]' in body
    assert 'id="community-risk-index"' in body
    assert 'id="sir"' in body
    assert 'id="gis-native-grid"' in body
    assert 'id="gis-lst-mean"' in body
    assert 'id="gis-validation"' in body
    assert 'LST_C = Raw×0.02−273.15；Mean = ΣLST_C / n_Q3' in body
    assert 'Publish = 1{validation_pass = true ∧ status = pass ∧ hard_failures = 0}' in body
    assert '缺失值处理' in body
    assert '已知局限' in body
    assert 'Open-Meteo' in body
    assert 'metric-explanations.js' in body


def test_public_risk_exposes_current_inputs_in_info_button(client, monkeypatch):
    weather = {
        'temperature': 36.0,
        'temperature_max': 38.0,
        'temperature_min': 28.0,
        'humidity': 72.0,
        'data_source': 'QWeather',
        'is_mock': False,
    }
    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda _location: (weather, False),
    )
    monkeypatch.setattr(
        'services.care_guidance.get_consecutive_hot_days',
        lambda _location, target_date=None, today_max=None: 3,
    )

    response = client.get('/risk?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'data-metric-info="heat_risk_score"' in body
    assert 'data-metric-info="heat_index"' in body
    assert '今天的天气风险' in body and '数据来源：QWeather' in body
    assert '这个分数只用来安排照护，官方预警请另外查看。' in body
    assert '今天最低（预报） 28.0°C' in body
    assert body.index('今天可以做的事') < body.index('分数主要来自哪里')
    assert '风险等级预览' in body and '不会改变提醒时间或推送内容' in body
    assert '较低门槛' in body and '较高门槛' in body
    assert '早一点' not in body and '晚一点' not in body
    assert 'data-metric-info="personal_threshold"' in body
    assert '连续高温' in body
    assert '3天' in body
    assert 'aria-label="查看' in body
    assert '系统不存老人姓名、电话、慢病或精确住址' not in body
    assert '你填写的账号和家庭资料会保存在服务器上' in body
    assert '短码和专属链接请只发给本人' in body
    assert '不会更改提醒时间和推送内容' in body


def test_public_risk_fails_closed_for_mock_weather(client, monkeypatch):
    weather = {
        'temperature': 20.0,
        'temperature_max': 25.0,
        'temperature_min': 15.0,
        'humidity': 60.0,
        'data_source': 'Demo',
        'is_mock': True,
    }
    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda _location: (weather, False),
    )

    response = client.get('/risk?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '天气更新中' in body
    assert '高温风险等级：低风险' not in body
    assert '综合分 0.0' not in body
    assert '风险等级暂不显示' in body
    assert '查看避暑地点' in body


def test_public_risk_fails_closed_when_required_weather_field_is_missing(client, monkeypatch):
    weather = {
        'temperature': 36.0,
        'temperature_max': 38.0,
        'temperature_min': None,
        'humidity': 72.0,
        'data_source': 'QWeather',
        'is_mock': False,
    }
    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda _location: (weather, False),
    )

    response = client.get('/risk?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '天气更新中' in body
    assert '高温风险等级：' not in body


def test_metric_info_script_supports_hover_focus_click_and_escape():
    script = (ROOT / 'static/js/metric-explanations.js').read_text(encoding='utf-8')

    assert "trigger: 'hover focus click'" in script
    assert 'instance._activeTrigger' in script
    assert "event.key !== 'Escape'" in script
    assert 'MutationObserver' in script
    assert 'escapeHtml' in script

# -*- coding: utf-8 -*-
"""指标解释目录、页面入口和交互资源的回归测试。"""
from datetime import date, timedelta
from html import unescape
import json
from pathlib import Path

from core.time_utils import today_local, utcnow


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


def test_transparency_page_renders_formula_index(client):
    response = client.get('/transparency')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '每一个风险数字都应该能被解释' in body
    assert 'H = min(1, 0.65×最大分量 + 0.0875×已知分量之和 + 昼夜叠加项)' in body
    assert '缺失时按 0 天' not in body
    assert 'id="aps-exploratory-score"' in body
    assert 'id="sys-prep-score"' in body
    assert 'id="community-risk-index"' in body
    assert 'id="community-static-screening"' in body
    assert 'id="sir"' in body
    assert 'id="gis-native-grid"' in body
    assert 'id="gis-lst-mean"' in body
    assert 'id="gis-water-lst-adjusted"' in body
    assert 'id="gis-e2sfca-accessibility"' in body
    assert 'id="gis-dual-axis-scores"' in body
    assert 'id="gis-validation"' in body
    assert 'clinic_protocol_v3.json' in body
    assert '单一机构' in body and '泊松回归' in body
    assert '个人结果只给行动分与等级' in body
    assert '公共七日预报不生成这个分数' in body
    assert '乡镇预报只查 Open-Meteo' in body
    for retired in (
        'clinical_action_thresholds_v2.json', 'NB2', 'sbIDR', '0.9505', '0.3812',
        '全县门诊拟合校准', '准确率约', '10%回退', '两层年龄修正会叠乘',
        '校正后的 1 km MODIS', '2,207 节点', '天气规则调整后没有再次归一化',
    ):
        assert retired not in body
    assert 'duchang_spatial_fusion_evidence.json' in body
    assert 'LST_C = Raw×0.02−273.15；Mean = ΣLST_C / n_Q3' in body
    assert 'Publish = 1{validation_pass = true ∧ status = pass ∧ hard_failures = 0}' in body
    assert '100×P(high)' not in body
    assert '45 分代理' not in body
    assert '30 分代理' not in body
    assert '默认 AQI 50 代理' not in body
    assert '使用稳定的中性代理值' not in body
    assert '缺失值处理' in body
    assert '已知局限' in body
    assert 'Open-Meteo' in body
    assert 'metric-explanations.js' in body


def test_public_catalog_and_each_visible_method_card_agree(client):
    """同时检查页面与浮层，避免只在不可见的 JSON 里找到正确文案。"""
    from core.metric_explanations import METRIC_EXPLANATIONS
    from core.status_content import FORBIDDEN_TERMS

    body = client.get('/transparency').get_data(as_text=True)
    catalog = body.split('id="metricExplanationCatalog" type="application/json">', 1)[1].split('</script>', 1)[0]
    assert json.loads(catalog) == METRIC_EXPLANATIONS
    for forbidden in FORBIDDEN_TERMS:
        assert forbidden.lower() not in body.lower()
    for item in METRIC_EXPLANATIONS.values():
        target = f'id="{item["anchor"]}"'
        assert body.count(target) == 1, target
        article = unescape(body.split(target, 1)[1].split('</article>', 1)[0])
        for field in ('title', 'summary', 'formula', 'missing', 'source_file'):
            assert item[field] in article, (target, field)
    for link in ('official-alerts', 'trip-reference', 'gis-round-trip', 'forecast-validation', 'privacy'):
        assert f'href="#{link}"' in body and body.count(f'id="{link}"') == 1


def test_three_theme_percentiles_and_county_maps_use_distinct_inputs():
    """只用合成资料核对并列分位，社区三项筛查不能套用县域主图权重。"""
    from core.metric_explanations import METRIC_EXPLANATIONS
    from scripts.gis.aging_grid import WEIGHTS
    from services.community_vulnerability_evidence import SCORING_THEME_FIELDS, _percentile_fractions

    screening = METRIC_EXPLANATIONS['community_static_screening']
    maps = METRIC_EXPLANATIONS['gis_dual_axis_scores']
    assert set(SCORING_THEME_FIELDS.values()) == {'age65_share_pct', 'q3_lst_c_mean', 'low_tree_cover_pct'}
    assert _percentile_fractions([1, 1, 2]) == [25, 25, 100]
    assert _percentile_fractions([1]) == [50]
    assert '并列数 − 1' in screening['variables'][1] and '/ 3' in screening['formula']
    assert WEIGHTS == (0.2, 0.2, 0.1, 0.1, 0.4)
    assert '0.4 × 人口项' in maps['formula'] and '0.2 × 地表项' in maps['formula']
    assert '默认方案' in maps['summary'] and '去掉地表项' in maps['method']
    road = ''.join(METRIC_EXPLANATIONS['gis_round_trip']['limitations'])
    assert '默认仅叠加往返资料，分数不变' in road
    assert '筛选有路程格会改变排名范围' in road and '原分占 80%' in road and '40 公里' in road


def test_daily_reminder_explanation_matches_provider_units_and_temperature_boundaries():
    """和风日降水量与逐小时概率最高值不能交换，缺少单位时保留独立温度项。"""
    from core.heat_inputs import COLD_DAY_C, HOT_DAY_C
    from core.hourly_reference_points import POINTS
    from core.metric_explanations import METRIC_EXPLANATIONS
    from services.forecast_service import weather_signals

    description = METRIC_EXPLANATIONS['forecast_daily_signals']['formula']
    assert f'最高温 ≥ {HOT_DAY_C:g}°C' in description
    assert f'最低温 ≤ {COLD_DAY_C:g}°C' in description
    assert '降水量 > 0 毫米' in description and '逐小时降水概率最高值 ≥ 50%' in description
    assert f'{len(POINTS)} 个公开乡镇驻地' in METRIC_EXPLANATIONS['trip_reference']['variables'][0]

    def signals(source, **weather):
        rows, _, _ = weather_signals({
            'data_source': source, 'temperature_max': HOT_DAY_C, 'temperature_min': COLD_DAY_C,
            **weather,
        })
        return {row['code'] for row in rows}

    both = {'heat', 'cold'}
    assert signals('QWeather', precipitation_mm=0.1) == both
    assert signals('QWeather', precipitation_mm=0.1, precipitation_unit='mm') == both | {'rain'}
    for pct in (49, 50):
        assert signals('Open-Meteo', precip_probability=pct, precip_probability_unit='%') == both
        codes = signals('Open-Meteo', precip_probability=pct, precip_probability_unit='%',
                        precip_probability_kind='hourly_max')
        assert codes == (both | {'rain'} if pct >= 50 else both)


def test_replay_explanation_keeps_unknown_outcomes_and_missed_forecasts_separate():
    """纯合成的连续日期，检验已知事件与成对日期的召回率分母不同。"""
    from core.clinic_counts import PRIMARY_EVENT
    from core.clinic_evaluation import Trial, threshold_report
    from core.metric_explanations import METRIC_EXPLANATIONS

    rows = [
        Trial(date(2099, 1, 1) + timedelta(days=i), 0, 1, outcome, probability, probability)
        for i, (outcome, probability) in enumerate([
            (PRIMARY_EVENT, 1.0), (PRIMARY_EVENT, 0.0), (PRIMARY_EVENT, None),
            (0, 1.0), (None, 1.0),
        ])
    ]
    stats = threshold_report(rows)
    assert stats['precision'] == stats['recall'] == 0.5
    assert stats['recall_all_known'] == 1 / 3
    assert stats['unknown_outcome'] == stats['positives_without_prediction'] == 1
    assert stats['matched'] == 3
    note = METRIC_EXPLANATIONS['forecast_validation']
    assert '未出预测的事件日计入分母' in note['formula']
    assert '不把没有记录的日期记为零人次' in note['missing']


def test_public_risk_exposes_current_inputs_in_info_button(client, monkeypatch):
    from core.weather_evidence import point_hash

    client.application.config.update(QWEATHER_CANONICAL_LOCATION='116.20,29.27')
    monkeypatch.setattr('services.family_revision.cached_week', lambda *a: None)
    weather = {
        'location': '都昌县', 'weather_point_hash': point_hash('116.20,29.27'),
        'temperature': 36.0,
        'temperature_max': 38.0,
        'temperature_min': 28.0,
        'temperature_range_date': today_local().isoformat(),
        'temperature_range_source': 'daily',
        'temperature_range_updated_at': utcnow().isoformat(),
        'temperature_estimated': False,
        'wind_speed_ms': 1.8,
        'humidity': 72.0,
        'data_source': 'QWeather',
        'observed_at': utcnow().isoformat(),
        'is_mock': False,
    }
    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda _location: (weather, False),
    )
    monkeypatch.setattr(
        'services.public_service.get_consecutive_hot_days',
        lambda _location, today_max=None, weather_data=None: 3,
    )

    response = client.get('/risk?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'data-metric-info="heat_risk_score"' in body
    assert 'data-metric-info="heat_index"' in body
    assert 'data-metric-info="personal_threshold"' in body
    assert '连续高温' in body
    assert '3天' in body
    assert 'aria-label="查看' in body
    assert '系统不存老人姓名、电话、慢病或精确住址' not in body
    assert '你主动填写的账户和家庭资料会保存在服务器' in body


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
    assert '当前风险：低风险' not in body
    assert '综合评分 0.0' not in body
    assert '风险等级暂不显示' in body
    assert '查看已录入的避暑资源' in body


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
    assert '当前风险：' not in body


def test_metric_info_script_supports_hover_focus_click_and_escape():
    script = (ROOT / 'static/js/metric-explanations.js').read_text(encoding='utf-8')

    assert "trigger: 'hover focus click'" in script
    assert 'instance._activeTrigger' in script
    assert "event.key !== 'Escape'" in script
    assert 'MutationObserver' in script
    assert 'escapeHtml' in script

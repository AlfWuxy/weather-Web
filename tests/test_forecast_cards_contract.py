"""通过首页和预报详情的真实渲染核对模型输入及三种指标的说明。"""
from datetime import date, timedelta
from html.parser import HTMLParser
import json
from unittest.mock import Mock, call

import pytest


START = date(2026, 7, 10)


class MetricButtons(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.contexts = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        context = values.get('data-metric-context')
        if tag == 'button' and context:
            key = values['data-metric-info']
            self.contexts.setdefault(key, []).append(json.loads(context))


@pytest.fixture
def forecasts(monkeypatch):
    week = [{
        'date': (START + timedelta(days=index)).isoformat(), 'temperature_max': 25.25,
        'temperature_min': 0, 'humidity': 60, 'condition': '多云', 'sunshine_duration_seconds': 21600,
    } for index in range(7)]
    weather = {}
    model = Mock(spec=['generate_7day_forecast'])
    model.generate_7day_forecast.return_value = ([], {})
    for module in ('blueprints.tools', 'services.user.dashboard_service'):
        monkeypatch.setattr(module + '.today_local', lambda: START)
        monkeypatch.setattr(module + '.get_qweather_forecast_with_cache',
                            lambda location, days=7: (week, False, {'source': 'QWeather'}))
        monkeypatch.setattr(module + '.get_weather_with_cache', lambda location: (weather, False))
        monkeypatch.setattr(module + '.get_forecast_service', lambda: model)
    return week, weather, model


@pytest.mark.parametrize('observation,expected', [
    ({'source': 'QWeather', 'temperature': 0, 'aqi': '0', 'pm25': '12.5'}, {'aqi': 0.0, 'pm25': 12.5}),
    pytest.param({'source': 'QWeather', 'temperature': 0, 'aqi': True, 'pm25': False},
                 {}, id='boolean-air-quality'),
    pytest.param({'source': 'QWeather', 'temperature': 0, 'aqi': '0', 'pm25': 10**450},
                 {'aqi': 0.0}, id='overflow-keeps-zero'),
    ({'data_source': 'QWeather', 'temperature': 3, 'aqi': 'Inf', 'pm25': 0}, {'pm25': 0.0}),
    ({'data_source': 'QWeather', 'temperature': 3, 'aqi': 9, 'is_mock': True}, {}),
    ({'data_source': 'QWeather', 'temperature': 12, 'temperature_max': 20, 'temperature_min': 8,
      'humidity': 60, 'aqi': 99.6, 'pm25': -2}, {'aqi': 99.6}),
    ({'data_source': 'QWeather', 'temperature': 12, 'aqi': 501, 'pm25': 0}, {'pm25': 0.0}),
    ({'data_source': 'other', 'temperature': 3, 'pm25': 4}, {}),
    ({'data_source': 'QWeather', 'temperature': None, 'aqi': 8}, {}),
])
def test_pages_pass_observed_air_quality_to_forecast(authenticated_client, forecasts, observation, expected):
    days, weather, model = forecasts
    weather.update(observation)
    for path in ('/dashboard', '/forecast-7day'):
        assert authenticated_client.get(path).status_code == 200
    assert model.generate_7day_forecast.call_args_list == [call(days, start_date=START, context=expected)] * 2


def test_pages_render_existing_forecast_metrics(authenticated_client, forecasts):
    days, _, model = forecasts
    sources = ('direct', 'current_observation_reuse', 'aqi_proxy', 'current_observation_aqi_proxy',
               'default_aqi_50', 'unknown')
    rows = []
    for index, source in enumerate(sources):
        rows.append({
            'date': days[index]['date'], 'probability_high_visits': 61.56 if index == 0 else 0,
            'composite_exposure': {
                'pre_clip_score': 72.3, 'final_score': 72, 'synergy_bonus': 0,
                'components': {'heat': 5, 'pm25': 0, 'humidity': 11},
                'inputs': {'pm25': {'source': source, 'used_value': 0, 'aqi_used': 42},
                           'humidity': {'used_value': 60, 'imputed': True},
                           'temp_min': {'used_value': 0, 'imputed': False}},
            },
            'visits': {'raw_point_estimate': 42.25, 'point_estimate': 40, 'baseline': 34,
                       'rr': 1.25, 'dow_factor': 0, 'std_estimate': 4.5,
                       'probability_method': 'normal_approximation' if index == 0 else 'fallback_0.1',
                       'guardrail_applied': (True, False, None)[index % 3], 'guardrail_cap': 40},
            'predictability': {'score': 65.36, 'label': '中', 'branch': 'external' if index == 0 else 'derived',
                               'raw_score': 65.36, 'inputs': {'external_score': 65, 'model_count': 0, 'lead_day': 1}},
        })
    model.generate_7day_forecast.return_value = (rows, {})
    source_labels = ['未来日直接值', '当前实况复用（非未来预报）', '未来日AQI×0.65代理', '当前实况AQI×0.65代理',
                     '默认AQI 50代理', '--', '--']
    for path in ('/dashboard', '/forecast-7day'):
        response = authenticated_client.get(path)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        buttons = MetricButtons(html).contexts
        exposure = buttons['forecast_exposure_score']
        assert [item['PM2.5来源'] for item in exposure] == source_labels
        assert [item['AQI代理输入'] for item in exposure] == ['--', '--', 42, 42, 42, '--', '--']
        assert exposure[0] == {
            '限幅前评分': 72.3, '最终评分': 72, '协同加分': 0, '热分项': 5, 'PM2.5分项': 0,
            '湿度分项': 11, '热夜分项': '--', 'PM2.5实际使用': '0.0 μg/m³', 'PM2.5来源': '未来日直接值',
            'AQI代理输入': '--', '湿度实际使用': '60.0%（插补）', '夜间最低温实际使用': '0.0°C（直接）',
        }
        assert set(exposure[-1].values()) == {'--'}
        visits = buttons['forecast_visit_probability']
        predictability = buttons['forecast_predictability']
        assert len(visits) == len(predictability) == 6
        expected_visit = {'本日概率': '61.6%', '概率所用原始门诊量': 42.25, '页面门诊量': 40,
                          '温度RR': 1.25, '季节基线': 34, '星期系数': 0, '历史P90阈值': '--',
                          '概率标准差': 4.5, '概率路径': '正态近似'}
        if path == '/forecast-7day':
            expected_visit['页面限幅'] = '是，上限 40.0'
            assert [row['页面限幅'] for row in visits[:3]] == ['是，上限 40.0', '否', '--']
            assert '门诊高负荷估算概率 61.6%' in html
        else:
            assert '高负荷 62.0%' in html
        assert visits[0] == expected_visit
        assert visits[1]['概率路径'] == '10%回退'
        assert predictability[0] == {
            '本日评分': 65.4, '等级': '中', '计算分支': '上游外部分数', '限幅前分数': 65.36,
            '外部分数输入': 65, '模型温差': '--', '提前天数': 1, '模型数量': 0,
            '提前期惩罚': '--', '多模型奖励': '--',
        }
        assert predictability[1]['计算分支'] == '本地推导公式'

# -*- coding: utf-8 -*-
"""Wave 2 门控、药物脆弱度、作息准备、热害/风扇判据、防线护栏与 fail-closed 回归测试。"""
import json
from pathlib import Path

import pytest

from core.constants import MEDICATION_CLASS_CODES
from core.normalization import rothfusz_heat_index_c
from core.status_content import FORBIDDEN_TERMS
from core.time_utils import today_local, utcnow
from services.agriculture_workbench import extract_closed_agricultural_exposure_summary
from services.ai_question_service import AIQuestionService
from services.chronic_risk_service import ChronicRiskService
from services.emergency_triage import triage_symptoms
from services.health_risk_service import HealthRiskService
from services.heat_action_service import HeatActionService
from services.weather_service import WeatherService


# ==============================================================================
# 1. 14 类闭合药码、Triple Whammy 与温和天/缺失天静态准备不归零
# ==============================================================================


def _synthetic_observation(**overrides):
    """仅用于离线回归。补齐合成实况的来源和真实时钟，验证生产输入门槛。"""
    return {
        'data_source': 'QWeather', 'observed_at': utcnow().isoformat(), 'quality_version': 1,
        'temperature': 32, 'humidity': 65, 'temperature_min': 26, 'temperature_max': 33,
        'temperature_range_date': today_local().isoformat(), 'temperature_range_source': 'daily',
        'temperature_range_updated_at': utcnow().isoformat(), 'temperature_estimated': False,
        'aqi_standard': 'cn-mee',
        'wind_speed': 1.5, 'wind_speed_unit': 'm/s', 'pressure': 1005, 'weather_condition': '多云',
        **overrides,
    }


def test_all_14_closed_medication_codes_and_none_semantics():
    med_codes_14 = sorted(c for c in MEDICATION_CLASS_CODES if c != 'NONE')
    assert len(med_codes_14) == 14
    assert set(med_codes_14) | {'NONE'} == set(MEDICATION_CLASS_CODES)

    chronic = ChronicRiskService()
    health = HealthRiskService()

    for code in med_codes_14:
        res_chronic = chronic.predict_individual_risk(
            {'age': 68, 'chronic_diseases': ['高血压'], 'medication_class_codes': [code]},
            _synthetic_observation(),
            target_diseases=['cardiovascular'],
        )
        assert res_chronic['status'] == 'ok'
        assert res_chronic['user_profile']['medication_class_codes'] == [code]
        assert res_chronic['user_profile']['med_profile_status'] == 'assessed'

        res_health = health.assess_personal_weather_health_risk(
            {'age': 68, 'chronic_diseases': ['高血压'], 'medication_class_codes': [code]},
            _synthetic_observation(temperature=36.5, temperature_max=38.0),
        )
        assert res_health['status'] == 'ok'
        assert res_health['layer3_vulnerability']['active_medication_codes'] == [code]
        assert res_health['layer3_vulnerability']['med_profile_status'] == 'assessed'

    res_none = health.assess_personal_weather_health_risk(
        {'age': 68, 'chronic_diseases': ['高血压'], 'medication_class_codes': ['NONE']},
        _synthetic_observation(temperature=36.5, temperature_max=38.0),
    )
    assert res_none['layer3_vulnerability']['active_medication_codes'] == []
    assert res_none['layer3_vulnerability']['v_med_physio'] == 0.0
    assert res_none['layer3_vulnerability']['med_profile_status'] == 'none_reported'


def test_triple_whammy_and_inhaler_cold_sensitivity():
    chronic = ChronicRiskService()

    base = chronic.predict_individual_risk(
        {'age': 70, 'chronic_diseases': ['高血压'], 'medication_class_codes': ['MED_RAAS']},
        _synthetic_observation(),
        target_diseases=['cardiovascular'],
    )
    tw = chronic.predict_individual_risk(
        {
            'age': 70,
            'chronic_diseases': ['高血压', '关节炎'],
            'medication_class_codes': ['MED_NSAID', 'MED_DIURETIC', 'MED_RAAS'],
        },
        _synthetic_observation(),
        target_diseases=['cardiovascular'],
    )

    assert base['triple_whammy_detected'] is False
    assert tw['triple_whammy_detected'] is True
    assert tw['med_marginal_modifier'] > base['med_marginal_modifier']
    assert 'med_triple_whammy' in {r['rule_id'] for r in tw['triggered_rules']}
    tw_msgs = ' '.join(item['advice'] for item in tw['recommendations'])
    assert '严禁自行停药或调整剂量' in tw_msgs

    inhaler_cold = chronic.predict_individual_risk(
        {'age': 66, 'chronic_diseases': ['慢阻肺'], 'medication_class_codes': ['MED_INHALER']},
        {'temperature': 1.0, 'temperature_min': -1.0, 'humidity': 55},
        target_diseases=['respiratory'],
    )
    inhaler_warm = chronic.predict_individual_risk(
        {'age': 66, 'chronic_diseases': ['慢阻肺'], 'medication_class_codes': ['MED_INHALER']},
        {'temperature': 30.0, 'temperature_min': 22.0, 'humidity': 55},
        target_diseases=['respiratory'],
    )
    assert (
        inhaler_cold['layer3_vulnerability']['v_med_physio']
        > inhaler_warm['layer3_vulnerability']['v_med_physio']
    )


def test_mild_and_missing_weather_retain_static_med_prep_and_routine_gates():
    health = HealthRiskService()
    profile = {
        'age': 72,
        'chronic_diseases': ['高血压', '糖尿病', '慢性肾病'],
        'medication_class_codes': ['MED_INSULIN', 'MED_DIURETIC', 'MED_NITRO_THYROID'],
        'med_storage_env_code': 'uncooled_high_heat',
        'med_supply_buffer_code': 'lt_7d',
        'med_climate_review_code': 'pending_review',
    }

    mild = health.assess_personal_weather_health_risk(
        profile,
        _synthetic_observation(temperature=22, temperature_max=24, temperature_min=18, humidity=55),
    )
    assert mild['status'] == 'ok'
    assert mild['layer1_weather_hazard']['H_t'] == pytest.approx(0.0)

    prep = mild['preparedness_checklist']
    assert prep['non_zero_in_mild_weather'] is True
    med_prep = prep['medication_preparedness']
    alert_codes = {item['code'] for item in med_prep['alerts']}
    assert 'STORAGE_HIGH_HEAT_RISK' in alert_codes
    assert 'SUPPLY_BUFFER_LT_7D' in alert_codes
    assert 'CLIMATE_MED_REVIEW_PENDING' in alert_codes
    assert '严禁自行停药或调整剂量' in med_prep['safety_notice']

    # 温和天亦完整展示冬夏反转作息窗口、开闭窗判据与限液慢病补水提示
    assert prep['outing_window']['season_mode'] == 'mild'
    assert prep['outing_window']['summer_avoid_window'] == '11:00-16:00'
    assert prep['outing_window']['winter_avoid_window'] == '05:00-09:00'
    assert prep['outing_window']['indoor_min_temp_c'] == pytest.approx(18.0)
    assert prep['hydration_guidance']['fluid_restricted'] is True
    assert '切勿盲目大量饮水' in prep['hydration_guidance']['guidance_zh']
    assert '严禁自行停药或调整剂量' in prep['hydration_guidance']['guidance_zh']

    # 即使天气完全缺失，静态药物储运/余药准备也必须保留且不归零
    missing_weather = health.assess_personal_weather_health_risk(profile, None)
    assert missing_weather['status'] == 'unavailable'
    assert missing_weather['preparedness_checklist']['non_zero_in_mild_weather'] is True
    assert len(missing_weather['preparedness_checklist']['medication_preparedness']['alerts']) >= 3


def test_summer_and_winter_inverted_outing_windows():
    health = HealthRiskService()
    profile = {'age': 68, 'chronic_diseases': ['冠心病']}

    summer = health.assess_personal_weather_health_risk(
        profile,
        _synthetic_observation(temperature=35, temperature_max=37, temperature_min=26, humidity=65),
    )
    assert summer['preparedness_checklist']['outing_window']['season_mode'] == 'warm'
    assert summer['preparedness_checklist']['outing_window']['avoid_window'] == '11:00-16:00'

    winter = health.assess_personal_weather_health_risk(
        profile,
        _synthetic_observation(temperature=2, temperature_max=6, temperature_min=-1, humidity=55),
    )
    assert winter['preparedness_checklist']['outing_window']['season_mode'] == 'cold'
    assert winter['preparedness_checklist']['outing_window']['inverted_pattern'] is True
    assert winter['preparedness_checklist']['outing_window']['avoid_window'] == '05:00-09:00'
    assert winter['preparedness_checklist']['outing_window']['indoor_min_temp_c'] == pytest.approx(18.0)


# ==============================================================================
# 2. 热指数显示范围、室内风扇条件与独立低温信号
# ==============================================================================


def test_heat_action_avoids_50_cap_and_enforces_rothfusz_domain():
    svc = HeatActionService()

    # 合成高温高湿，热指数可高于 50°C。超过显示范围则不提供外推的精确温度。
    hi_probe = rothfusz_heat_index_c(37.0, 70.0)
    assert hi_probe['domain_valid'] is True
    assert hi_probe['heat_index_c'] >= 54.0

    extreme = svc.calculate_heat_risk(
        _synthetic_observation(temperature=38.0, temperature_min=28.0, temperature_max=38.0, humidity=70.0),
        consecutive_hot_days=1,
    )
    assert extreme['status'] == 'ok'
    assert extreme['heat_index'] is None
    assert extreme['heat_index_reason'] == 'outside_display_range'
    assert extreme['risk_score'] >= 75.0
    assert extreme['risk_level'] == 'extreme'
    assert sum(item['weight'] for item in svc.build_risk_reasons(extreme)) == 100

    cool = svc.calculate_heat_risk(_synthetic_observation(temperature=24.0, humidity=75.0, temperature_min=18.0))
    assert cool['heat_index'] is None
    assert cool['heat_index_domain_valid'] is False

    dry_hot = svc.calculate_heat_risk(
        _synthetic_observation(temperature=36.0, humidity=30.0, temperature_min=24.0, temperature_max=37.0)
    )
    assert dry_hot['heat_index'] == pytest.approx(36.16, abs=0.01)
    assert dry_hot['heat_index_domain_valid'] is True
    assert dry_hot['fan_safety']['quadrant'] == 'indoor_conditions_unverified'
    assert dry_hot['fan_safety']['fan_allowed'] is None


def test_heat_action_missing_inputs_explicit_degraded_and_cold_branch():
    svc = HeatActionService()

    degraded = svc.calculate_heat_risk(_synthetic_observation(temperature=35.0, humidity=65.0, temperature_min=None))
    assert degraded['status'] == 'degraded'
    assert degraded['degraded'] is True
    assert degraded['night_min'] is None
    assert degraded['consecutive_hot_days'] is None
    assert 'temperature_min' in degraded['missing_fields']
    assert 'consecutive_hot_days' in degraded['missing_fields']
    assert degraded['risk_score'] is None
    assert '实况' in degraded['heat_notice']
    assert svc.build_risk_reasons(degraded) == []

    unavail = svc.calculate_heat_risk({'humidity': 65.0})
    assert unavail['status'] == 'unavailable'
    assert unavail['risk_score'] is None

    mock_res = svc.calculate_heat_risk({'temperature': 35.0, 'is_mock': True})
    assert mock_res['status'] == 'unavailable'
    assert mock_res['risk_score'] is None

    cold = svc.calculate_heat_risk(
        _synthetic_observation(temperature=2.0, temperature_min=-2.0, temperature_max=8.0, humidity=55.0)
    )
    assert cold['cold_branch']['active'] is True
    assert cold['cold_branch']['morning_peak_avoidance_window'] is None
    assert cold['cold_branch']['indoor_min_temp_c'] is None
    assert '预报最低' in cold['cold_branch']['guidance_zh']


# ==============================================================================
# 3. WeatherService：24h 序列缓存/缺失标 unavailable_24h 与 AQI 门控开闭窗不自相矛盾
# ==============================================================================


def test_weather_service_24h_series_cache_and_unavailable_flag(monkeypatch):
    ws = WeatherService()
    ws.qweather_api_key = 'test-key'
    from datetime import datetime
    clock = datetime.fromisoformat('2026-07-15T00:00+08:00')
    today_str = clock.date().isoformat()
    monkeypatch.setattr('services.weather_service.utcnow', lambda: clock)
    monkeypatch.setattr('services.weather_service.today_local', lambda: clock.date())
    sample_hourly = [
        {
            'fxTime': f'{today_str}T{h:02d}:00+08:00',
            'temp': str(20 + (h % 8)),
            'humidity': '65',
            'windSpeed': '6',
            'pop': '15',
        }
        for h in range(24)
    ]

    monkeypatch.setattr(ws, '_fetch_qweather_hourly_24h_payload', lambda _loc: {
        'code': '200', 'hourly': sample_hourly, 'updateTime': clock.isoformat(),
    })
    summary = ws._get_qweather_hourly_extremes(ws._get_location('都昌'))
    assert summary['temperature_max'] == pytest.approx(27.0)
    assert summary['temperature_min'] == pytest.approx(20.0)
    assert summary['temperature_range_confidence'] == 'high'
    assert summary['temperature_range_hours'][0] == [clock.isoformat(), 20]

    cached = ws.get_qweather_hourly_24h('都昌', use_cache=True)
    assert cached['available'] is True
    assert cached['hourly_mode'] == 'qweather_24h'
    assert len(cached['hourly_series']) == 24
    assert cached['hourly_series'][0]['time'] == f'{today_str}T00:00:00+08:00'
    assert cached['hourly_series'][0]['precip_probability'] == pytest.approx(15.0)
    assert len(cached['hourly_temps']) == 24

    # 缺 24h 数据时显式标记 unavailable_24h，绝不编造序列
    ws2 = WeatherService()
    ws2.qweather_api_key = 'test-key'
    monkeypatch.setattr(ws2, '_fetch_qweather_hourly_24h_payload', lambda _loc: None)
    missing = ws2.get_qweather_hourly_24h('都昌', use_cache=False)
    assert missing['available'] is False
    assert missing['hourly_mode'] == 'unavailable_24h'
    assert missing['hourly_series'] == []
    assert missing['hourly_temps'] is None


def test_weather_window_ventilation_gate_never_contradicts():
    ws = WeatherService()

    # 高湿 (>85%) + 重污染 (AQI >= 100)：强制关窗 + 空气净化/湿式清扫，绝不同时输出“开窗通风”
    polluted_humid = {
        **_synthetic_observation(air_observed_at=utcnow().isoformat(), pm25=75),
        'temperature': 29.0,
        'humidity': 92.0,
        'aqi': 168,
        'air_quality_available': True,
        'is_forecast': False,
    }
    gate = ws.evaluate_window_ventilation_gate(polluted_humid)
    assert gate['window_action'] == 'close_and_purify'
    assert gate['force_close_window'] is True
    assert gate['allow_open_window'] is False

    alert = ws.generate_weather_alert('都昌', polluted_humid)
    assert alert is not None
    joined_recs = ' '.join(alert['recommendations'])
    assert '关闭门窗' in joined_recs
    assert '湿式清扫' in joined_recs
    assert '开窗通风' not in joined_recs

    # 高湿 (>85%) + 空气优良实况 (is_air_quality_available 为真且 AQI < 100)：允许早晚/夜间适时开窗
    now_iso = utcnow().isoformat()
    clean_humid = {
        'source': 'QWeather', 'aqi_standard': 'cn-mee',
        'observed_at': now_iso,
        'air_observed_at': now_iso,
        'temperature': 28.0,
        'humidity': 90.0,
        'aqi': 58,
        'pm25': 18.0,
        'air_quality_available': True,
        'is_forecast': False,
    }
    clean_gate = ws.evaluate_window_ventilation_gate(clean_humid)
    assert clean_gate['window_action'] == 'open_morning_evening_night'
    assert clean_gate['allow_open_window'] is True
    clean_alert = ws.generate_weather_alert('都昌', clean_humid)
    assert clean_alert is not None
    assert any('开窗' in r and 'AQI 58' in r for r in clean_alert['recommendations'])

    # 预报数据、缺 AQI 或缺少真实和风空气质量溯源：严禁输出盲目开窗建议
    for bad_weather in (
        {'temperature': 28.0, 'humidity': 90.0},
        {'temperature': 28.0, 'humidity': 90.0, 'aqi': 58, 'air_quality_available': True},
        {'temperature': 28.0, 'humidity': 90.0, 'aqi': 40, 'is_forecast': True, 'air_quality_available': False},
    ):
        hold_gate = ws.evaluate_window_ventilation_gate(bad_weather)
        assert hold_gate['window_action'] == 'hold_no_blind_open'
        assert hold_gate['allow_open_window'] is False
        recs_text = ' '.join(ws._generate_recommendations([{'type': '高湿度', 'severity': '中'}], weather_data=bad_weather))
        assert '暂不建议盲目开窗通风' in recs_text
        assert '适时开窗通风' not in recs_text
        assert '保持室内通风' not in recs_text


# ==============================================================================
# 4. HealthRiskService：Layer 1-5 正交、缺天气 fail-closed、I13 APS 语义
# ==============================================================================


def test_health_risk_service_fail_closed_and_i13_aps_semantics():
    svc = HealthRiskService()

    # 缺天气或 Mock 天气严格 fail-closed，绝不静默使用 T=20/RH=60/AQI=50 与 VI=45/burden=30 算分
    for bad_weather in (None, {}, {'humidity': 60}, {'temperature': 30, 'is_mock': True}):
        out = svc.assess_personal_weather_health_risk(
            {'age': 70, 'chronic_diseases': ['高血压'], 'med_supply_buffer_code': 'MED_SUPPLY_LT_3D'},
            bad_weather,
        )
        assert out['status'] == 'unavailable'
        assert out['action_priority_score'] is None
        assert out['aps_score'] is None
        assert out['final_score'] is None
        assert out['risk_score'] is None
        assert out['preparedness_checklist']['medication_preparedness']['alerts']

    # 个人评分独立于缺失的社区档案，不制造社区分或概率。
    ok = svc.assess_personal_weather_health_risk(
        {'age': 70, 'chronic_diseases': ['高血压'], 'medication_class_codes': ['MED_RAAS']},
        _synthetic_observation(
            temperature=36.5, temperature_max=38, temperature_min=27.5, humidity=70,
            aqi=135, pm25=45, air_quality_available=True, air_observed_at=utcnow().isoformat(),
        ),
    )
    assert ok['status'] == 'ok'
    assert ok['score_role'] == 'exploratory_action_priority'
    assert ok['action_priority_score'] == pytest.approx(ok['aps_score'])
    assert ok['final_score'] == pytest.approx(ok['aps_score'])
    assert ok['risk_score'] == pytest.approx(ok['aps_score'])
    assert ok['risk_probabilities']['is_disease_probability'] is False
    assert ok['community_context']['vulnerability_index'] is None
    assert ok['community_context']['burden_score'] is None
    assert ok['fusion_breakdown']['community_used_in_score'] is False
    assert ok['risk_probabilities']['high'] is None
    assert len(ok['model_paths']) == 3
    assert all('contribution' not in p for p in ok['model_paths'])
    assert ok['layer5_aps']['aps_score'] == ok['aps_score']


# ==============================================================================
# 5. 农业默认关闭只读桥接、急诊红旗词、medical_kb 与 AI 禁停药防线
# ==============================================================================


def test_agriculture_bridge_default_disabled_and_emergency_triage_keywords():
    summary = extract_closed_agricultural_exposure_summary(app=None, user_id=1)
    assert summary == {
        'enabled': False,
        'exposure_mode': 'standard_baseline',
        'agri_intensity_code': None,
        'source': 'disabled',
    }

    for kw in ('热射病', '中暑', '高热无汗', '意识模糊', '少尿', '无尿', '严重脱水', '剧烈胸痛'):
        res = triage_symptoms(f'家中老人今日高温后出现{kw}')
        assert res['is_emergency'] is True
        assert kw in res['matched_keywords']


def test_medical_kb_and_ai_guardrails_block_self_stop_and_dosage():
    kb_path = Path(__file__).resolve().parents[1] / 'data' / 'medical_kb.json'
    entries = json.loads(kb_path.read_text(encoding='utf-8'))
    med_entry = next(item for item in entries if item.get('title') == '慢病患者用药提醒')
    assert '遇高温或寒潮切勿自行停药或增减药量' in med_entry['content']
    assert '余药' in med_entry['content'] and '取药' in med_entry['content']
    assert not any(ch.isdigit() for ch in med_entry['content'])  # 不统一规定余药天数或剂量
    for item in entries:
        blob = f"{item.get('title', '')} {item.get('content', '')}"
        for term in FORBIDDEN_TERMS:
            assert term not in blob

    ai = AIQuestionService(
        api_key='test-key',
        api_base='https://example.com/v1',
        allowed_models=['test-model'],
    )
    prompt = ai.build_system_prompt('高血压夏天能停药吗？')
    assert '切勿自行停药或增减药量' in prompt

    unsafe_reply = (
        '天气很热可以先多喝水。建议您今日直接停药观察两天。每日3片即可。'
    )
    filtered = ai.filter_safe_response(unsafe_reply, question='高血压能停药吗？')
    assert '建议您今日直接停药' not in filtered
    assert '每日3片' not in filtered
    assert '切勿自行停药或增减药量' in filtered

    safe_negated_reply = '高温天切勿自行停药或增减药量，请携带药单联系医师/药师评估。'
    kept = ai.filter_safe_response(safe_negated_reply, question='高血压能停药吗？')
    assert '高温天切勿自行停药或增减药量' in kept

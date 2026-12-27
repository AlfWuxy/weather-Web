# -*- coding: utf-8 -*-
"""
全面测试所有服务模块
"""
import sys
import traceback
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))

pytestmark = pytest.mark.manual

def test_dlnm_service():
    """测试 DLNM 风险服务"""
    print('\n1. 测试 DLNM 风险服务...')
    try:
        from services.dlnm_risk_service import DLNMRiskService
        dlnm = DLNMRiskService()
        
        # 测试RR计算
        rr, breakdown = dlnm.calculate_rr(25)
        print(f'   ✅ RR计算正常: 温度25°C的RR={rr:.3f}')
        
        # 测试极端天气识别
        events = dlnm.identify_extreme_weather_events(38)
        print(f'   ✅ 极端天气识别: {len(events)}个事件')
        
        # 测试模型摘要
        summary = dlnm.get_model_summary()
        print(f'   ✅ 模型状态: {summary.get("status", "未知")}')
        if dlnm.mmt:
            print(f'   MMT: {dlnm.mmt:.1f}°C')
        
        return
    except Exception as e:
        print(f'   ❌ 错误: {e}')
        traceback.print_exc()
        pytest.fail(f"DLNM风险服务测试失败: {e}")

def test_forecast_service():
    """测试预报服务"""
    print('\n2. 测试预报服务...')
    try:
        from services.forecast_service import ForecastService
        fs = ForecastService()
        
        status = fs.get_service_status()
        assert status['protocol_matches']
        forecasts, summary = fs.generate_7day_forecast([20, 22, 25, 23, 21, 19, 18])
        assert len(forecasts) == 7 and summary['scenario']
        assert summary['high_risk_days'] is None and summary['total_expected_visits'] is None
        assert all(d['visits']['probability_high_visits'] is None for d in forecasts)
        return
    except Exception as e:
        print(f'   ❌ 错误: {e}')
        traceback.print_exc()
        pytest.fail(f"预报服务测试失败: {e}")

def test_community_service():
    """测试社区风险服务"""
    print('\n3. 测试社区风险服务...')
    try:
        from services.community_risk_service import CommunityRiskService
        cs = CommunityRiskService()
        
        communities = cs.get_all_communities()
        print(f'   ✅ 加载社区: {len(communities)}个')
        
        # 测试脆弱性计算
        vi = cs.calculate_vulnerability_index({
            'elderly_ratio': 0.5,
            'chronic_disease_ratio': 0.2,
            'green_space_ratio': 0.1
        })
        assert vi['vulnerability_index'] is None and not vi['ranking_eligible']
        assert vi['level'] == '数据不足'
        result = cs.generate_community_risk_map({'temperature': 30})
        assert not result['macro_weather']['available']
        assert not result['management_suggestions']
        return
    except Exception as e:
        print(f'   ❌ 错误: {e}')
        traceback.print_exc()
        pytest.fail(f"社区风险服务测试失败: {e}")

def test_chronic_service():
    """测试慢病风险服务"""
    print('\n4. 测试慢病风险服务...')
    try:
        from services.chronic_risk_service import ChronicRiskService
        cr = ChronicRiskService()
        
        # 测试个体风险预测
        result = cr.predict_individual_risk(
            {'age': 70, 'chronic_diseases': ['高血压', '冠心病']},
            {'temperature': 32, 'aqi': 100}
        )
        print(f'   ✅ 个体风险预测: 等级={result["overall_risk"]["level"]}')
        assert result['status'] == 'ok'
        print(f'   RR={result["overall_risk"]["rr"]:.2f}')
        print(f'   建议数: {len(result["recommendations"])}')
        
        # 测试人群风险预测
        pop_result = cr.predict_population_risk({}, {'temperature': 35})
        assert pop_result['status'] == 'unavailable'
        assert pop_result['overall_summary']['highest_rr'] is None
        assert pop_result['reason'] == 'outside_profile_range'
        known = cr.predict_population_risk({}, {'temperature': 32})
        # 现有旧曲线没有核对 60 岁以上就诊口径，不作分层排名。
        assert known['status'] == 'unavailable'
        assert known['reason'] == 'unverified_outcome'
        assert known['stratified_risks'] == {} and not known['high_risk_groups']
        assert known['overall_summary']['highest_rr'] is None
        
        return
    except Exception as e:
        print(f'   ❌ 错误: {e}')
        traceback.print_exc()
        pytest.fail(f"慢病风险服务测试失败: {e}")

@pytest.mark.network
def test_weather_service():
    """实时资料缺失时先核实空状态，不能把空温度打印成成功取数。"""
    from core.constants import DEFAULT_CITY_LABEL
    from core.heat_inputs import observed_temperature
    from core.weather_evidence import point_hash, point_identity
    from services.weather_service import WeatherService

    service = WeatherService()
    weather = service.get_current_weather(DEFAULT_CITY_LABEL)
    extreme = service.identify_extreme_weather(weather)
    if weather.get("data_tier") == "unavailable":
        assert weather["temperature"] is None
        assert weather.get("data_source") == "Unavailable"
        assert extreme == {"status": "unavailable", "is_extreme": None, "conditions": []}
        pytest.skip("都昌公共点实时温度不可用，已验证缺数状态")
    assert weather["location"] == DEFAULT_CITY_LABEL
    assert weather["data_source"] in {"Open-Meteo", "QWeather"}
    assert weather["is_mock"] is False
    assert weather["weather_point_hash"] == point_hash(service.canonical_location)
    assert point_identity(weather, service.canonical_location)
    assert observed_temperature(weather) is not None
    assert extreme["status"] == "ok"
    assert isinstance(extreme["is_extreme"], bool)
    assert extreme["is_extreme"] == bool(extreme["conditions"])
    print(f'都昌公共点 · {weather["data_source"]} · {weather["observed_at"]}')


def _run_manual_case(test_func):
    """Allow running pytest-style tests from __main__ for manual smoke checks."""
    try:
        test_func()
        return True
    except BaseException:
        return False

if __name__ == '__main__':
    print('=' * 60)
    print('全面测试所有服务模块')
    print('=' * 60)
    
    results = {
        'DLNM风险服务': _run_manual_case(test_dlnm_service),
        '预报服务': _run_manual_case(test_forecast_service),
        '社区风险服务': _run_manual_case(test_community_service),
        '慢病风险服务': _run_manual_case(test_chronic_service),
        '天气服务': _run_manual_case(test_weather_service)
    }
    
    print('\n' + '=' * 60)
    print('测试结果汇总')
    print('=' * 60)
    
    passed = 0
    failed = 0
    for name, result in results.items():
        status = '✅ 通过' if result else '❌ 失败'
        print(f'  {name}: {status}')
        if result:
            passed += 1
        else:
            failed += 1
    
    print(f'\n总计: {passed} 通过, {failed} 失败')
    
    if failed > 0:
        sys.exit(1)

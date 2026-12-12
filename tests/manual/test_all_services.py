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
        print(f'   ✅ 服务状态正常: 历史数据{status["weather_history_days"]}天')
        
        # 测试7天预测
        forecast_temps = [20, 22, 25, 23, 21, 19, 18]
        forecasts, summary = fs.generate_7day_forecast(forecast_temps)
        print(f'   ✅ 7天预测成功: 高风险天数={summary["high_risk_days"]}')
        print(f'   预计总门诊: {summary["total_expected_visits"]:.0f}人次')
        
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
        print(f'   ✅ 脆弱性指数: VI={vi["vulnerability_index"]:.2f} ({vi["level"]})')
        
        # 测试风险地图生成
        result = cs.generate_community_risk_map({'temperature': 30})
        print(f'   ✅ 风险地图生成: {len(result.get("rankings", []))}个社区排名')
        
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
            {'temperature': 35, 'aqi': 100}
        )
        print(f'   ✅ 个体风险预测: 等级={result["overall_risk"]["level"]}')
        print(f'   RR={result["overall_risk"]["rr"]:.2f}')
        print(f'   建议数: {len(result["recommendations"])}')
        
        # 测试人群风险预测
        pop_result = cr.predict_population_risk({}, {'temperature': 35})
        print(f'   ✅ 人群风险预测: 最高风险群体={pop_result["overall_summary"]["highest_risk_group"]}')
        
        return
    except Exception as e:
        print(f'   ❌ 错误: {e}')
        traceback.print_exc()
        pytest.fail(f"慢病风险服务测试失败: {e}")

def test_weather_service():
    """固定上游响应，核实有温度和无实况时的行为。"""
    from unittest.mock import patch
    from services.weather_service import WeatherService

    ws = WeatherService()
    ws.use_openmeteo_fallback = True
    # 本地契约不依赖密钥、网络或当日天气。真实接口由独立联调脚本检查。
    sample = {'temperature': 35.0, 'data_source': 'Open-Meteo'}
    with patch.object(ws, '_qweather_is_configured', return_value=False), patch.object(
        ws, '_get_openmeteo_weather', side_effect=[sample, None]
    ) as source:
        weather = ws.get_current_weather('都昌')
        assert weather == sample
        extreme = ws.identify_extreme_weather(weather)
        assert extreme['is_extreme'] is True
        assert [row['type'] for row in extreme['conditions']] == ['高温']

        missing = ws.get_current_weather('都昌')
        assert source.call_count == 2
        assert missing['is_mock'] is True
        assert missing['data_source'] == 'Unavailable'
        assert not {'temperature', 'temperature_min', 'temperature_max', 'aqi'} & missing.keys()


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


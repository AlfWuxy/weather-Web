# -*- coding: utf-8 -*-
"""
机器学习预测服务 - 支持多分类疾病预测
包含多种天气因素：温度、湿度、体感温度、风速、降水量、日照等
"""
import json
import joblib
import logging
import math
import numpy as np
import os
import threading
from core.time_utils import now_local
from core.weather_values import DEFAULT_SUNSHINE_SECONDS, sunshine_seconds
from services.ml_personal_risk import interpret_personal_risk
from services.model_features import AGE_GROUP_NAMES, SEASON_NAMES, season_code
from utils.parsers import numeric_age_group

logger = logging.getLogger(__name__)

GENERIC_ERROR_MESSAGE = '服务暂时不可用，请稍后再试'
EXPECTED_SKLEARN_VERSION = os.getenv('ML_EXPECTED_SKLEARN_VERSION', '1.7.2')
_ml_service_instance = None
_ml_service_lock = threading.Lock()


def get_ml_service():
    """获取 ML 预测服务单例，避免重复加载模型。"""
    global _ml_service_instance
    if _ml_service_instance is None:
        with _ml_service_lock:
            if _ml_service_instance is None:
                _ml_service_instance = MLPredictionService()
    return _ml_service_instance


def _major_minor_version(version):
    parts = str(version).strip().split('.')
    if len(parts) < 2:
        return str(version).strip()
    return '.'.join(parts[:2])


def _is_sklearn_compatible(runtime_version, expected_version):
    return _major_minor_version(runtime_version) == _major_minor_version(expected_version)


def _validate_model_info(info):
    """旧训练配置允许缺项。已提供的公开字段必须符合训练脚本写出的形状。"""
    if not isinstance(info, dict):
        raise ValueError('模型配置必须为对象')
    for field in ('model_name', 'model_type', 'description'):
        if not isinstance(info.get(field, ''), str):
            raise ValueError('模型描述无效')
    for field in ('classes', 'feature_cols', 'weather_features'):
        labels = info.get(field, [])
        if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
            raise ValueError('模型配置列表无效')
    for field in ('accuracy', 'f1_score'):
        metric = info.get(field, 0)
        if type(metric) not in (int, float) or not 0 <= metric <= 1:
            raise ValueError('模型指标无效')
    weights = info.get('feature_importance', {})
    if not isinstance(weights, dict) or not all(
        type(value) in (int, float) and math.isfinite(value) for value in weights.values()
    ):
        raise ValueError('特征权重无效')


class MLPredictionService:
    """基于机器学习模型的多分类预测服务"""
    
    def __init__(self):
        self.model = None
        self.scaler = None
        self.label_encoder = None
        self.model_loaded = False
        self.model_info = {}
        
        # 天气特征默认值（用于缺失值填充）
        self.weather_defaults = {
            'tmean': 15.0,
            'tmin': 10.0,
            'tmax': 20.0,
            'feels_like': 14.0,
            'humidity': 70.0,
            'wind_speed': 2.5,
            'precipitation': 0.0,
            # 历史字段名为 sunshine_hours，但训练集单位实际为秒
            'sunshine_hours': DEFAULT_SUNSHINE_SECONDS
        }
        
        # 疾病-天气关联矩阵（用于风险调整）
        self.disease_weather_sensitivity = {
            '上呼吸道疾病': {'low_temp': 1.5, 'high_humidity': 1.2, 'low_humidity': 1.3},
            '支气管炎': {'low_temp': 1.4, 'high_humidity': 1.3},
            '肺气肿': {'low_temp': 1.6, 'low_humidity': 1.2},
            '高血压': {'low_temp': 1.4, 'high_temp': 1.3, 'temp_change': 1.5},
            '胃肠炎': {'high_temp': 1.4, 'high_humidity': 1.3},
            '慢性胃炎': {'high_temp': 1.2, 'stress': 1.3},
            '心血管疾病': {'low_temp': 1.5, 'high_temp': 1.4, 'temp_change': 1.6}
        }
        
        # 加载模型
        self._load_model()
    
    def _load_model(self):
        """加载训练好的模型"""
        versions = {}
        try:
            import sklearn
            runtime_sklearn_version = sklearn.__version__
            versions = {
                'runtime_sklearn_version': runtime_sklearn_version,
                'expected_sklearn_version': EXPECTED_SKLEARN_VERSION,
            }
            if not _is_sklearn_compatible(runtime_sklearn_version, EXPECTED_SKLEARN_VERSION):
                self.model_info = versions
                self.model_info['error'] = (
                    f"scikit-learn 版本不兼容: runtime={runtime_sklearn_version}, "
                    f"expected={EXPECTED_SKLEARN_VERSION}"
                )
                logger.error(self.model_info['error'])
                self.model_loaded = False
                return

            base_path = os.path.dirname(os.path.dirname(__file__))
            models_path = os.path.join(base_path, 'models')
            
            # 在局部读完并验证后一起发布，不让半份配置或异常内容进入公开状态。
            model = joblib.load(os.path.join(models_path, 'disease_predictor.pkl'))
            scaler = joblib.load(os.path.join(models_path, 'scaler.pkl'))
            encoder = joblib.load(os.path.join(models_path, 'label_encoder.pkl'))
            with open(os.path.join(models_path, 'feature_config.json'), 'r', encoding='utf-8') as f:
                info = json.load(f)
            _validate_model_info(info)
            info.pop('error', None)
            info.update(versions, sklearn_compatible=True)
            self.model, self.scaler, self.label_encoder = model, scaler, encoder
            self.model_info = info
            self.model_loaded = True
            logger.info(
                "ML模型加载成功: accuracy=%.2f%%, classes=%s",
                info.get('accuracy', 0) * 100, len(info.get('classes', [])),
            )
        except Exception as exc:
            logger.warning("ML模型加载失败: %s", type(exc).__name__)
            self.model_info = {**versions, 'error': '模型加载失败'}
            self.model_loaded = False

    def _calculate_feels_like(self, temp, humidity, wind_speed):
        """计算体感温度"""
        # 简化的体感温度计算
        if temp <= 10:
            # 风寒指数 (适用于低温)
            feels_like = 13.12 + 0.6215 * temp - 11.37 * (wind_speed ** 0.16) + 0.3965 * temp * (wind_speed ** 0.16)
        elif temp >= 27:
            # 热指数 (适用于高温)
            feels_like = temp + 0.33 * (humidity / 100.0 * 6.105 * np.exp(17.27 * temp / (237.7 + temp))) - 4.0
        else:
            feels_like = temp
        return feels_like
    
    def predict_disease_risk(self, user_info, weather_info=None):
        """
        预测个人疾病风险（多分类）
        
        参数:
        - user_info: 用户信息 {age, gender}
        - weather_info: 天气信息 {
            temperature/tmean, tmin, tmax, feels_like,
            humidity, wind_speed, precipitation, sunshine_hours,
            aqi, month
          }
        
        返回:
        - 多分类预测结果
        """
        if not self.model_loaded:
            return {
                'success': False,
                'error': '模型未加载',
                'predictions': []
            }
        
        try:
            # 提取用户信息
            age = user_info.get('age', 40)
            gender = user_info.get('gender', '男')
            
            # 时间特征
            now = now_local()
            month = int(weather_info.get('month', now.month)) if weather_info else now.month
            weekday = now.weekday()
            hour = now.hour
            
            # 计算派生特征
            season = season_code(month)
            age_group = numeric_age_group(age)
            gender_code = 1 if gender in ['男', '男性'] else 0
            
            # 提取天气特征
            if weather_info:
                # 温度 - 支持多种参数名
                tmean = weather_info.get('tmean', weather_info.get('temperature', self.weather_defaults['tmean']))
                tmin = weather_info.get('tmin', weather_info.get('temperature_min', tmean - 5))
                tmax = weather_info.get('tmax', weather_info.get('temperature_max', tmean + 5))
                
                # 湿度
                humidity = weather_info.get('humidity', self.weather_defaults['humidity'])
                
                # 风速
                wind_speed = weather_info.get('wind_speed', self.weather_defaults['wind_speed'])
                
                # 体感温度 - 如果没提供则计算
                feels_like = weather_info.get('feels_like')
                if feels_like is None:
                    feels_like = self._calculate_feels_like(tmean, humidity, wind_speed)
                
                # 降水量
                precipitation = weather_info.get('precipitation', self.weather_defaults['precipitation'])

                # 日照时长（统一为秒）
                sunshine_hours = self._normalize_sunshine_seconds(weather_info)
            else:
                tmean = self.weather_defaults['tmean']
                tmin = self.weather_defaults['tmin']
                tmax = self.weather_defaults['tmax']
                feels_like = self.weather_defaults['feels_like']
                humidity = self.weather_defaults['humidity']
                wind_speed = self.weather_defaults['wind_speed']
                precipitation = self.weather_defaults['precipitation']
                sunshine_hours = self._normalize_sunshine_seconds(None)
            
            # 检查模型特征列
            feature_cols = self.model_info.get('feature_cols', [])
            
            # 根据模型配置构建特征向量
            if 'tmean' in feature_cols:
                # 新模型（包含天气特征）
                features = np.array([[
                    age, gender_code, month, season, age_group, weekday, hour,
                    tmean, tmin, tmax, feels_like, humidity,
                    wind_speed, precipitation, sunshine_hours
                ]])
            else:
                # 旧模型（仅基本特征）
                features = np.array([[age, gender_code, month, season, age_group, weekday, hour]])
            
            # 标准化
            features_scaled = self.scaler.transform(features)
            
            # 预测概率
            probabilities = self.model.predict_proba(features_scaled)[0]
            
            # 获取所有疾病的预测概率
            predictions = []
            for idx, prob in enumerate(probabilities):
                disease_name = self.label_encoder.classes_[idx]
                
                # 应用天气敏感度调整
                adjusted_prob = self._adjust_probability_by_weather(
                    disease_name, prob, weather_info
                )
                original_prob = float(prob)
                applied_multiplier = (
                    float(adjusted_prob) / original_prob
                    if original_prob > 0
                    else 1.0
                )

                predictions.append({
                    'disease': disease_name,
                    'probability': float(adjusted_prob),
                    'percentage': f"{adjusted_prob*100:.1f}%",
                    'original_probability': original_prob,
                    # 天气调整后各类别没有再次归一化，所以页面按关注分展示。
                    'weather_multiplier': round(applied_multiplier, 4),
                    'weather_adjusted_score': round(float(adjusted_prob) * 100.0, 2),
                })
            
            # 按概率排序
            predictions.sort(key=lambda x: x['probability'], reverse=True)
            
            personal_risk = interpret_personal_risk(age, predictions, weather_info)

            # 可解释输出（复用慢病规则）
            explain = None
            triggered_rules = []
            rule_version = None
            try:
                from services.chronic_risk_service import ChronicRiskService
                chronic_service = ChronicRiskService()
                top_disease = predictions[0]['disease'] if predictions else ''
                disease_type = 'general'
                if any(k in top_disease for k in ['心', '血压', '冠心', '心力']):
                    disease_type = 'cardiovascular'
                elif any(k in top_disease for k in ['呼吸', '肺', '支气管', '哮喘']):
                    disease_type = 'respiratory'
                elif any(k in top_disease for k in ['胃', '肠', '消化']):
                    disease_type = 'digestive'
                rr_proxy = 1.0 + (min(max(personal_risk['risk_score'], 0), 100) / 100.0) * 0.8
                explain_context = {
                    'age': age,
                    'temperature': tmean,
                    'rr': rr_proxy,
                    'disease_type': disease_type,
                    'chronic_diseases': [],
                    'has_chronic_disease': False,
                    'disease_count': 0,
                    'aqi': weather_info.get('aqi', 50) if weather_info else 50,
                    'hot_night': False,
                    'hot_night_temp': weather_info.get('tmin', 22) if weather_info else 22,
                    'heat_wave_days': weather_info.get('heat_wave_days', 0) if weather_info else 0,
                    'cold_wave_days': weather_info.get('cold_wave_days', 0) if weather_info else 0
                }
                explain, triggered_rules = chronic_service.build_explain(explain_context, personal_risk['recommendations'])
                rule_version = chronic_service.rules_version
            except Exception:
                explain = None
            
            return {
                'success': True,
                'user_profile': {
                    'age': age,
                    'gender': gender,
                    'age_group': AGE_GROUP_NAMES[numeric_age_group(age)]
                },
                'predictions': predictions[:10],  # 返回前10个预测
                'top_prediction': predictions[0] if predictions else None,
                **personal_risk,
                'explain': explain,
                'rule_version': rule_version,
                'triggered_rules': triggered_rules,
                'model_info': {
                    'accuracy': f"{self.model_info.get('accuracy', 0)*100:.1f}%",
                    'model_type': self.model_info.get('model_name', 'RandomForest'),
                    'classification_type': self.model_info.get('model_type', 'multiclass'),
                    'total_classes': len(self.label_encoder.classes_),
                    'feature_importance': self.model_info.get('feature_importance', {})
                },
                'weather_conditions': {
                    'temperature': tmean,
                    'feels_like': feels_like,
                    'humidity': humidity,
                    'wind_speed': wind_speed,
                    'precipitation': precipitation,
                    'season': SEASON_NAMES[season_code(month)]
                }
            }
            
        except Exception as exc:
            logger.error("ML疾病风险预测失败: %s", type(exc).__name__)
            return {
                'success': False,
                'error': GENERIC_ERROR_MESSAGE,
                'predictions': []
            }
    
    def _adjust_probability_by_weather(self, disease, prob, weather_info):
        """根据天气条件调整疾病概率"""
        if not weather_info or disease not in self.disease_weather_sensitivity:
            return prob
        
        sensitivity = self.disease_weather_sensitivity[disease]
        adjustment = 1.0
        
        temp = weather_info.get('tmean', weather_info.get('temperature', 15))
        humidity = weather_info.get('humidity', 70)
        
        # 低温调整
        if 'low_temp' in sensitivity and temp < 10:
            adjustment *= sensitivity['low_temp'] * (1 + (10 - temp) / 20)
        
        # 高温调整
        if 'high_temp' in sensitivity and temp > 30:
            adjustment *= sensitivity['high_temp'] * (1 + (temp - 30) / 20)
        
        # 高湿度调整
        if 'high_humidity' in sensitivity and humidity > 80:
            adjustment *= sensitivity['high_humidity']
        
        # 低湿度调整
        if 'low_humidity' in sensitivity and humidity < 40:
            adjustment *= sensitivity['low_humidity']
        
        # 限制调整幅度
        adjusted = min(prob * adjustment, 0.95)
        return adjusted
    
    def predict_community_risk(self, community_info, weather_info):
        """
        预测社区健康风险（多分类版本）
        """
        if not self.model_loaded:
            return {
                'success': False,
                'error': '模型未加载'
            }
        
        try:
            community_name = community_info.get('name', '未知社区')
            elderly_ratio = community_info.get('elderly_ratio', 0)
            population = community_info.get('population', 0)
            
            # 模拟不同年龄段人群的预测
            age_groups = [
                {'age': 8, 'ratio': 0.08, 'name': '儿童'},
                {'age': 25, 'ratio': 0.15, 'name': '青年'},
                {'age': 45, 'ratio': 0.22, 'name': '中年'},
                {'age': 65, 'ratio': 0.35, 'name': '老年'},
                {'age': 80, 'ratio': 0.20, 'name': '高龄'}
            ]
            
            # 根据社区老龄化率调整
            if elderly_ratio > 0.4:
                age_groups[3]['ratio'] = 0.40
                age_groups[4]['ratio'] = 0.25
                age_groups[1]['ratio'] = 0.10
            elif elderly_ratio > 0.3:
                age_groups[3]['ratio'] = 0.38
                age_groups[4]['ratio'] = 0.22
            
            # 聚合预测结果
            disease_risk = {}
            total_risk_score = 0
            all_factors = []
            has_prediction = False
            
            for group in age_groups:
                result = self.predict_disease_risk(
                    {'age': group['age'], 'gender': '男'},
                    weather_info
                )
                
                if result['success']:
                    has_prediction = True
                    for pred in result['predictions'][:5]:
                        disease = pred['disease']
                        if disease not in disease_risk:
                            disease_risk[disease] = 0
                        disease_risk[disease] += pred['probability'] * group['ratio']
                    
                    total_risk_score += result['risk_score'] * group['ratio']
                    
                    # 收集风险因素
                    for factor in result.get('risk_factors', []):
                        if group['name'] in ['老年', '高龄'] and factor not in all_factors:
                            all_factors.append(factor)
            
            if not has_prediction:
                return {'success': False, 'error': GENERIC_ERROR_MESSAGE}

            # 排序疾病风险
            sorted_risks = sorted(disease_risk.items(), key=lambda x: x[1], reverse=True)
            
            # 风险等级
            if total_risk_score >= 60:
                risk_level = '高风险'
                risk_color = 'danger'
            elif total_risk_score >= 40:
                risk_level = '中风险'
                risk_color = 'warning'
            else:
                risk_level = '低风险'
                risk_color = 'success'
            
            # 高风险人群分析
            high_risk_groups = []
            if elderly_ratio > 0.3:
                high_risk_groups.append('老年人群体')
            
            if weather_info:
                temp = weather_info.get('tmean', weather_info.get('temperature', 20))
                aqi = weather_info.get('aqi', 50)
                
                if temp < 10:
                    high_risk_groups.extend(['心血管疾病患者', '呼吸系统疾病患者'])
                if temp > 32:
                    high_risk_groups.extend(['心血管疾病患者', '户外工作者'])
                if aqi > 100:
                    high_risk_groups.append('呼吸系统疾病患者')
            
            return {
                'success': True,
                'community': community_name,
                'risk_score': round(total_risk_score, 1),
                'risk_level': risk_level,
                'risk_color': risk_color,
                'disease_risks': [
                    {'disease': d, 'risk': round(r * 100, 1), 'percentage': f'{r*100:.1f}%'} 
                    for d, r in sorted_risks[:8]
                ],
                'high_risk_groups': list(set(high_risk_groups)),
                'risk_factors': all_factors[:5],
                'recommendations': self._generate_community_recommendations(
                    elderly_ratio, weather_info, sorted_risks
                ),
                'model_accuracy': f"{self.model_info.get('accuracy', 0)*100:.1f}%"
            }
            
        except Exception as exc:
            logger.error("ML社区风险预测失败: %s", type(exc).__name__)
            return {
                'success': False,
                'error': GENERIC_ERROR_MESSAGE
            }

    def _normalize_sunshine_seconds(self, weather_info):
        """模型直调沿用自己的填充值，旧字段超过一天时不能推断为秒。"""
        default_seconds = self.weather_defaults['sunshine_hours']
        try:
            return sunshine_seconds(weather_info, default_seconds=default_seconds, clamp_explicit_hours=True)
        except ValueError:
            logger.warning("旧字段 sunshine_hours 单位不明确，已回退默认秒值")
            return default_seconds

    def _generate_community_recommendations(self, elderly_ratio, weather_info, disease_risks):
        """生成社区健康建议"""
        recommendations = []
        
        if elderly_ratio > 0.3:
            recommendations.append('加强对独居老人的健康巡访')
            recommendations.append('社区卫生站做好应急药品储备')
        
        if weather_info:
            temp = weather_info.get('tmean', weather_info.get('temperature', 20))
            aqi = weather_info.get('aqi', 50)
            humidity = weather_info.get('humidity', 70)
            
            if temp < 5:
                recommendations.append('开放社区暖心驿站')
                recommendations.append('提醒居民注意防寒保暖')
            elif temp < 10:
                recommendations.append('关注独居老人保暖情况')
            
            if temp > 35:
                recommendations.append('设立防暑降温点')
                recommendations.append('关注独居老人防暑情况')
            elif temp > 32:
                recommendations.append('提醒居民多饮水避暑')
            
            if aqi > 150:
                recommendations.append('发布空气质量红色预警')
                recommendations.append('建议居民减少户外活动')
            elif aqi > 100:
                recommendations.append('发布空气质量提醒')
                recommendations.append('建议敏感人群减少外出')
            
            if humidity > 85:
                recommendations.append('提醒居民注意室内通风除湿')
        
        # 基于疾病风险
        if disease_risks:
            top_diseases = [d[0] for d in disease_risks[:3]]
            if any('呼吸' in d or '支气管' in d for d in top_diseases):
                recommendations.append('开展呼吸道疾病预防宣教')
            if any('胃' in d or '肠' in d for d in top_diseases):
                recommendations.append('加强食品卫生宣传')
        
        if not recommendations:
            recommendations.append('保持常规健康管理工作')
        
        return recommendations
    
    def get_model_status(self):
        """获取模型状态"""
        return {
            'model_loaded': self.model_loaded,  # 添加明确的 model_loaded 字段
            'loaded': self.model_loaded,  # 保持向后兼容
            'model_name': self.model_info.get('model_name', 'Unknown'),
            'model_type': self.model_info.get('model_type', 'unknown'),
            'accuracy': self.model_info.get('accuracy', 0),
            'f1_score': self.model_info.get('f1_score', 0),
            'classes': self.model_info.get('classes', []),
            'feature_cols': self.model_info.get('feature_cols', []),
            'weather_features': self.model_info.get('weather_features', []),
            'description': self.model_info.get('description', ''),
            'runtime_sklearn_version': self.model_info.get('runtime_sklearn_version', ''),
            'expected_sklearn_version': self.model_info.get('expected_sklearn_version', EXPECTED_SKLEARN_VERSION),
            'sklearn_compatible': self.model_info.get('sklearn_compatible', self.model_loaded),
            'error': self.model_info.get('error', '')
        }


# 测试
if __name__ == '__main__':
    service = MLPredictionService()

    print("\n" + "=" * 60)
    print("测试多分类ML预测服务")
    print("=" * 60)

    # 测试个人预测（包含完整天气因素）
    result = service.predict_disease_risk(
        {'age': 70, 'gender': '男'},
        {
            'temperature': 5,
            'tmean': 5,
            'tmin': 0,
            'tmax': 10,
            'humidity': 85,
            'wind_speed': 5.5,
            'precipitation': 2.0,
            'aqi': 120,
            'month': 1
        }
    )

    print("\n个人预测结果摘要:")
    print(f"  success: {bool(result.get('success'))}")
    print(f"  risk_level: {result.get('risk_level', '--')}")
    print(f"  risk_score: {result.get('risk_score', '--')}")

    # 测试社区预测
    result = service.predict_community_risk(
        {'name': '牛家垄周村', 'elderly_ratio': 0.67, 'population': 132},
        {'temperature': 5, 'humidity': 85, 'aqi': 120, 'month': 1}
    )

    print("\n社区预测结果摘要:")
    print(f"  success: {bool(result.get('success'))}")
    print(f"  risk_level: {result.get('risk_level', '--')}")
    print(f"  risk_score: {result.get('risk_score', '--')}")

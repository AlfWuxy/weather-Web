# -*- coding: utf-8 -*-
"""
模块二：健康风险评估服务

功能：
1) 社区脆弱性指数计算（供管理后台使用）
2) 个人天气参考分与分项敏感性。未建立个人结局概率，不作诊断。
"""
import math
from datetime import timedelta
from fractions import Fraction

from core.db_models import Community, MedicalRecord
from core.time_utils import utcnow
from services.assessment_inputs import check_screening
from core.heat_inputs import measurement
from services.assessment_guidance import checked_profile, partial_guidance, personal_inputs


class HealthRiskService:
    """健康风险评估服务类"""

    def __init__(self):
        self.model_version = 'health-risk-fusion-2.2'

    # ---------------------------
    # 社区脆弱性（兼容旧接口）
    # ---------------------------
    def calculate_community_vulnerability_index(self, community_data):
        """
        计算社区脆弱性指数（0-100）。
        """
        elderly_ratio = self._clamp(self._to_float(community_data.get('elderly_ratio'), 0.0), 0.0, 1.0)
        chronic_ratio = self._clamp(self._to_float(community_data.get('chronic_disease_ratio'), 0.0), 0.0, 1.0)
        medical_accessibility = self._clamp(self._to_float(community_data.get('medical_accessibility'), 50.0), 0.0, 100.0)
        env_quality = self._clamp(self._to_float(community_data.get('env_quality_score'), 50.0), 0.0, 100.0)

        aging_score = elderly_ratio * 100.0 * 0.30
        disease_score = chronic_ratio * 100.0 * 0.35
        medical_score = (100.0 - medical_accessibility) * 0.20
        env_score = (100.0 - env_quality) * 0.15

        vulnerability_index = self._clamp(aging_score + disease_score + medical_score + env_score, 0.0, 100.0)
        risk_level = self._bucket_three(vulnerability_index, low=30.0, high=60.0, labels=('低', '中', '高'))

        return {
            'vulnerability_index': round(vulnerability_index, 2),
            'risk_level': risk_level,
            'level': risk_level,
            'breakdown': {
                'aging_score': round(aging_score, 2),
                'disease_score': round(disease_score, 2),
                'medical_score': round(medical_score, 2),
                'env_score': round(env_score, 2)
            }
        }

    # ---------------------------
    # 个人风险评估（主入口）
    # ---------------------------
    def assess_personal_weather_health_risk(self, user_profile, weather_data, screening=None):
        """
        五项自评先分流。可评分时另算四种删项结果，历史接口的概率相关数值返回空。
        """
        check = check_screening(screening)
        if check.status != 'complete':
            return {'status': check.status, 'risk_score': None, 'risk_level': None}

        from services.chronic_risk_service import get_chronic_service
        from services.dlnm_risk_service import get_dlnm_service
        from services.weather_service import WeatherService

        def pause(reason):
            return {'status': 'unavailable', 'reason': reason, 'risk_score': None, 'risk_level': None}

        profile = checked_profile(user_profile)
        if not profile:
            return pause('profile')
        weather, reason = personal_inputs(weather_data)
        if reason:
            return pause(reason)
        screening_data = check.answers
        community_context = self._build_community_context(profile['community'])
        if (not isinstance(community_context, dict) or community_context.get('imputed') is not False
                or community_context.get('vulnerability_source') != 'community_table'
                or community_context.get('population_available') is not True
                or community_context.get('burden_available') is not True
                or measurement(community_context.get('vulnerability_index'), 0, 100) is None
                or measurement(community_context.get('burden_score'), 0, 100) is None):
            return pause('community')

        # 温度项只使用本次实况。不接受没有日期和来源的滞后列表。
        dlnm = get_dlnm_service()
        if getattr(dlnm, 'model_trained', False) is not True:
            return pause('model')
        base_rr, rr_breakdown = dlnm.calculate_rr(
            weather['temperature'], lag_temperatures=None, disease_type='general', age=profile['age']
        )
        if (not isinstance(rr_breakdown, dict) or rr_breakdown.get('calculation_branch') != 'trained_model'
                or rr_breakdown.get('error') or type(base_rr) not in (float, int)
                or not 0 < base_rr < math.inf):
            return pause('model')
        temp_score = self._clamp((float(base_rr) - 1.0) / 1.2 * 100.0, 0.0, 100.0)
        personal_susceptibility = self._calc_personal_susceptibility_score(profile)
        model_a_score = self._clamp(
            0.50 * temp_score + 0.28 * personal_susceptibility + 0.22 * self._aqi_score(weather['aqi']),
            0.0,
            100.0
        )

        # 路径 B：规则暴露（空气/湿度/极端天气）+ 即时筛查
        weather_service = WeatherService()
        extreme = weather_service.identify_extreme_weather(weather)
        extreme_score = self._clamp(len(extreme.get('conditions', [])) * 25.0, 0.0, 100.0)
        humidity_score = self._humidity_score(weather['humidity'])
        aqi_score = self._aqi_score(weather['aqi'])
        screening_score = self._screening_score(screening_data)
        model_b_score = self._clamp(
            0.30 * extreme_score + 0.30 * aqi_score + 0.15 * humidity_score + 0.25 * screening_score,
            0.0,
            100.0
        )

        # 路径 C：社区脆弱性 + 社区近期负担 + 个体基础敏感性
        community_score = self._clamp(
            0.65 * community_context['vulnerability_index'] + 0.35 * community_context['burden_score'],
            0.0,
            100.0
        )
        model_c_score = self._clamp(
            0.40 * community_score + 0.35 * personal_susceptibility + 0.25 * temp_score,
            0.0,
            100.0
        )

        # 慢病专项（用于病种风险与解释）
        chronic_service = get_chronic_service()
        chronic_result = chronic_service.predict_individual_risk(
            {
                'age': profile['age'],
                'gender': profile['gender'],
                'chronic_diseases': profile['chronic_diseases']
            },
            weather
        )
        if not isinstance(chronic_result, dict):
            return pause('model')
        overall = chronic_result.get('overall_risk')
        diseases = chronic_result.get('disease_risks')
        if (not isinstance(overall, dict) or type(overall.get('score')) not in (int, float)
                or measurement(overall.get('score'), 0, 100) is None
                or not isinstance(diseases, dict) or not diseases):
            return pause('model')
        for row in diseases.values():
            if (not isinstance(row, dict) or row.get('dlnm_calculation_branch') != 'trained_model'
                    or type(row.get('risk_score')) not in (int, float)
                    or measurement(row.get('risk_score'), 0, 100) is None):
                return pause('model')
        chronic_overall_score = overall['score']

        raw_scores = (model_a_score, model_b_score, model_c_score, chronic_overall_score)
        model_paths = []
        for name, value, inner, weight in zip(
            ('温度与易感性', '天气与自评', '社区与易感性', '慢病参考'),
            raw_scores, (0.45, 0.30, 0.25, 1.0), (0.3825, 0.255, 0.2125, 0.15),
        ):
            model_paths.append({
                'name': name, 'score': round(value, 1), 'path_weight': inner,
                'weight': weight, 'contribution': round(value * weight, 2),
            })
        fused_score, risk_level, sensitivity = self._weighted_scenarios(model_paths, raw_scores)
        path_fused_score = sum(
            score * path['path_weight'] for score, path in zip(raw_scores[:3], model_paths)
        )

        component_scores = {
            '温度风险': round(temp_score, 1),
            '空气质量风险': round(aqi_score, 1),
            '湿度风险': round(humidity_score, 1),
            '极端天气暴露': round(extreme_score, 1),
            '个体易感性': round(personal_susceptibility, 1),
            '即时健康筛查': round(screening_score, 1),
            '社区脆弱性': round(community_context['vulnerability_index'], 1),
            '社区病例负担': round(community_context['burden_score'], 1),
        }

        # 不透传其他模块中的疾病断言与固定饮水建议。
        plan = partial_guidance(screening_data, weather)
        advice = plan['advice'] + plan['signals']
        explain = {'reasons': self._top_component_reasons(component_scores)[:4], 'actions': advice}
        recommendations = [{'category': '当时的安排', 'advice': s} for s in advice]
        weather.pop('weather_point_hash', None)

        # 停用未作个人结局校准的概率、区间和矩阵。保留字段以兼容旧读取端。
        return {
            'status': 'complete',
            'risk_score': round(fused_score, 1),
            'risk_level': risk_level,
            'path_sensitivity': sensitivity,
            'risk_interval': {'status': 'disabled_uncalibrated', 'low': None, 'high': None},
            'risk_probabilities': {'low': None, 'medium': None, 'high': None},
            'high_risk_probability': None,
            'probability_status': 'disabled_uncalibrated',
            'cap_semantics': {'severity': 'unknown', 'urgency': 'unknown', 'certainty': 'unknown'},
            'impact_likelihood': {'impact_score': None, 'likelihood_score': None, 'matrix_score': None},
            'model_paths': model_paths,
            'fusion_breakdown': {
                'path_fused_score': round(path_fused_score, 2),
                'chronic_overall_score': round(chronic_overall_score, 2),
                'final_score': round(fused_score, 1),
                'contribution_total': round(sum(path['contribution'] for path in model_paths), 2),
            },
            'component_scores': component_scores,
            'community_context': community_context,
            'screening': screening_data,
            'weather': weather,
            'disease_risks': chronic_result.get('disease_risks', {}),
            'recommendations': recommendations,
            'explain': explain,
            'rule_version': chronic_result.get('rule_version'),
            'triggered_rules': [],
            'methodology': [
                '只用本次实况温度、易感性和空气质量作为第一项',
                '极端天气、空气质量、湿度和自评作为第二项',
                '社区背景、易感性和温度作为第三项',
                '前三项依次按 45%、30%、25% 加权，再取 85%，另外 15% 来自慢病参考',
                '逐次拿掉一项，保持其余权重的比例，检查参考档位的变化',
                '这些是规则分数，不能推算个人发病概率'
            ],
            'model_version': self.model_version,
            'rr_breakdown': rr_breakdown
        }

    # ---------------------------
    # 兼容旧接口（已废弃）
    # ---------------------------
    def assess_user_risk(self, user_id):
        """旧接口：保留兼容。"""
        return None

    def generate_community_risk_map_data(self):
        """旧接口：保留兼容。"""
        return []

    # ---------------------------
    # 内部工具函数
    # ---------------------------
    def _screening_score(self, screening):
        outdoor_map = {'low': 15.0, 'medium': 35.0, 'high': 60.0}
        symptom_map = {'none': 0.0, 'mild': 35.0}
        hydration_map = {'good': 0.0, 'normal': 15.0, 'poor': 42.0}
        adherence_map = {'good': 0.0, 'not_applicable': 0.0, 'partial': 22.0, 'poor': 45.0}
        sleep_map = {'good': 0.0, 'fair': 15.0, 'poor': 35.0}
        score = (
            0.30 * symptom_map[screening['symptom_level']]
            + 0.25 * outdoor_map[screening['outdoor_exposure']]
            + 0.15 * hydration_map[screening['hydration']]
            + 0.20 * adherence_map[screening['medication_adherence']]
            + 0.10 * sleep_map[screening['sleep_quality']]
        )
        return self._clamp(score, 0.0, 100.0)

    def _calc_personal_susceptibility_score(self, profile):
        age = profile['age']
        if age >= 80:
            age_score = 95.0
        elif age >= 70:
            age_score = 78.0
        elif age >= 60:
            age_score = 62.0
        elif age >= 45:
            age_score = 45.0
        else:
            age_score = 28.0

        disease_count = len(profile['chronic_diseases'])
        chronic_score = 12.0 if disease_count == 0 else self._clamp(45.0 + disease_count * 14.0, 45.0, 98.0)

        male_cardio_bonus = 8.0 if profile['gender'] == '男' and age >= 55 else 0.0
        female_elder_bonus = 5.0 if profile['gender'] == '女' and age >= 70 else 0.0

        return self._clamp(
            0.55 * age_score + 0.40 * chronic_score + male_cardio_bonus + female_elder_bonus,
            0.0,
            100.0
        )

    def _build_community_context(self, community_name):
        default_vi = 45.0
        default_burden_score = 30.0
        if not community_name:
            return {
                'community': '未设置',
                'population': None,
                'elderly_ratio': None,
                'chronic_disease_ratio': None,
                'vulnerability_index': default_vi,
                'vulnerability_level': '中',
                'cases_30d': None,
                'burden_per_1000': None,
                'burden_score': default_burden_score,
                'source': 'user_profile_missing',
                'source_label': '个人资料未设置社区',
                'vulnerability_source': 'default_proxy',
                'vulnerability_source_label': '默认中性 VI 代理值',
                'population_source': 'missing',
                'burden_source': 'unavailable_no_community',
                'population_available': False,
                'burden_available': False,
                'imputed': True,
                'imputed_fields': ['vulnerability_index', 'burden_score'],
                'warnings': [
                    '个人资料未设置社区，社区 VI 使用 45 分中性代理值。',
                    '社区名缺失，30 日门诊记录与每千人负担无法计算，模型使用 30 分中性负担代理值。'
                ]
            }

        profile_data = None
        try:
            from services.community_risk_service import get_community_service
            profile_data = get_community_service().get_community_profile(community_name)
        except Exception:
            profile_data = None

        community_row = Community.query.filter_by(name=community_name).first()
        population = None
        elderly_ratio = None
        chronic_ratio = None
        vulnerability_index = default_vi
        vulnerability_level = '中'
        source = 'unmatched_community'
        source_label = '未匹配社区表或内置档案'
        population_source = 'missing'
        vulnerability_source = 'default_proxy'
        vulnerability_source_label = '默认中性 VI 代理值'
        imputed_fields = []
        warnings = []

        if community_row:
            source = 'community_table'
            source_label = '社区表实时记录'
            raw_population = community_row.population
            if type(raw_population) is int and raw_population > 0:
                population = raw_population
                population_source = 'community_table'
            else:
                imputed_fields.append('population')
                warnings.append('社区表缺少有效人口，每千人负担无法计算。')
            if community_row.elderly_ratio is not None:
                elderly_ratio = self._clamp(self._to_float(community_row.elderly_ratio), 0.0, 1.0)
            if community_row.chronic_disease_ratio is not None:
                chronic_ratio = self._clamp(self._to_float(community_row.chronic_disease_ratio), 0.0, 1.0)
            if measurement(community_row.vulnerability_index, 0, 100) is not None:
                vulnerability_index = float(community_row.vulnerability_index)
                vulnerability_source = 'community_table'
                vulnerability_source_label = '社区表 VI'
                if community_row.risk_level:
                    vulnerability_level = str(community_row.risk_level)
            else:
                imputed_fields.append('vulnerability_index')
                warnings.append('社区表缺少 VI，当前使用 45 分中性代理值。')
        elif profile_data:
            source = 'bundled_profile'
            source_label = '内置社区档案'
            raw_population = int(self._to_float(profile_data.get('population'), 0.0))
            if raw_population > 0:
                population = raw_population
                population_source = 'bundled_profile'
            if profile_data.get('elderly_ratio') is not None:
                elderly_ratio = self._clamp(self._to_float(profile_data.get('elderly_ratio')), 0.0, 1.0)
            if profile_data.get('chronic_disease_ratio') is not None:
                chronic_ratio = self._clamp(self._to_float(profile_data.get('chronic_disease_ratio')), 0.0, 1.0)
            imputed_fields.append('vulnerability_index')
            warnings.append('未匹配社区表 VI，当前使用 45 分中性代理值。')
        else:
            imputed_fields.extend(['population', 'vulnerability_index'])
            warnings.extend([
                '未匹配社区表或内置档案，社区 VI 使用 45 分中性代理值。',
                '人口数缺失，每千人负担无法计算。'
            ])

        burden = self._community_recent_burden(community_name, population, window_days=30)
        cases_30d = burden['cases']
        burden_per_1000 = burden['per_1000']
        burden_available = burden['available']
        if burden_available:
            burden_score = self._clamp(burden_per_1000 * 8.0, 0.0, 100.0)
            burden_source = 'medical_records_30d_per_1000'
        else:
            burden_score = default_burden_score
            burden_source = burden['reason']
            imputed_fields.append('burden_score')
            if burden['reason'] == 'unavailable_query_failed':
                warnings.append('30 日门诊记录查询失败，模型使用 30 分中性负担代理值。')
            else:
                warnings.append('因人口数缺失，30 日每千人负担无法计算，模型使用 30 分中性负担代理值。')

        # 保持字段顺序稳定，方便页面与导出结果审计。
        imputed_fields = list(dict.fromkeys(imputed_fields))
        warnings = list(dict.fromkeys(warnings))

        return {
            'community': community_name,
            'population': population,
            'elderly_ratio': round(elderly_ratio, 4) if elderly_ratio is not None else None,
            'chronic_disease_ratio': round(chronic_ratio, 4) if chronic_ratio is not None else None,
            'vulnerability_index': round(vulnerability_index, 1),
            'vulnerability_level': vulnerability_level,
            'cases_30d': int(cases_30d) if cases_30d is not None else None,
            'burden_per_1000': round(burden_per_1000, 3) if burden_per_1000 is not None else None,
            'burden_score': round(burden_score, 1),
            'source': source,
            'source_label': source_label,
            'vulnerability_source': vulnerability_source,
            'vulnerability_source_label': vulnerability_source_label,
            'population_source': population_source,
            'burden_source': burden_source,
            'population_available': population is not None and population > 0,
            'burden_available': burden_available,
            'imputed': bool(imputed_fields),
            'imputed_fields': imputed_fields,
            'warnings': warnings
        }

    def _community_recent_burden(self, community_name, population, window_days=30):
        try:
            end_time = utcnow()
            start_time = end_time - timedelta(days=max(7, int(window_days or 30)))
            query = MedicalRecord.query.filter(MedicalRecord.community == community_name)
            query = query.filter(MedicalRecord.visit_time >= start_time, MedicalRecord.visit_time <= end_time)
            cases = int(query.count())
        except Exception:
            return {
                'cases': None,
                'per_1000': None,
                'available': False,
                'reason': 'unavailable_query_failed'
            }

        pop = max(int(population or 0), 0)
        if pop <= 0:
            return {
                'cases': cases,
                'per_1000': None,
                'available': False,
                'reason': 'unavailable_missing_population'
            }
        return {
            'cases': cases,
            'per_1000': cases * 1000.0 / pop,
            'available': True,
            'reason': 'medical_records_30d_per_1000'
        }

    def _aqi_score(self, aqi):
        if aqi <= 50:
            return 8.0
        if aqi <= 100:
            return 24.0
        if aqi <= 150:
            return 48.0
        if aqi <= 200:
            return 72.0
        if aqi <= 300:
            return 88.0
        return 96.0

    def _humidity_score(self, humidity):
        if humidity < 35:
            return self._clamp((35.0 - humidity) * 2.4, 0.0, 100.0)
        if humidity > 75:
            return self._clamp((humidity - 75.0) * 2.6, 0.0, 100.0)
        return 12.0

    @staticmethod
    def _weighted_scenarios(paths, raw_scores):
        """每次只移去一条规则，给剩余项目按原比例配权。分档使用未舍入的分数。"""
        if len(paths) != 4 or len(raw_scores) != 4:
            raise ValueError('评估路径数不符')
        w = [p['weight'] for p in paths]
        def valid(v, lo, hi):
            return type(v) in (int, float) and lo <= v <= hi and math.isfinite(v)

        if not all(valid(v, 0, 1) and v > 0 for v in w):
            raise ValueError('评估权重不完整')
        if not all(valid(v, 0, 100) for v in raw_scores):
            raise ValueError('评估分项不完整')
        weights = [Fraction(str(value)) for value in w]
        if sum(weights) != 1:
            raise ValueError('评估权重总和有误')
        values = [Fraction(str(value)) for value in raw_scores]

        def combine(omit):
            # 基准和删项都在原始分项的小数表示上计算，分档前不转浮点。
            keep = [i for i in range(4) if i != omit]
            score = sum(values[i] * weights[i] for i in keep) / sum(weights[i] for i in keep)
            level = HealthRiskService._bucket_three(
                score, low=40, high=70, labels=('低风险', '中风险', '高风险')
            )
            return float(round(score, 1)), level

        score, original = combine(None)
        rows = []
        for j, path in enumerate(paths):
            value, level = combine(j)
            rows.append({
                'omit': path['name'], 'score': value, 'level': level,
                'changed': level != original
            })
        return score, original, {
            'changed_count': sum(item['changed'] for item in rows), 'scenarios': rows
        }

    def _top_component_reasons(self, component_scores):
        labels = {
            '温度风险': '温度暴露已偏离舒适区',
            '空气质量风险': '空气质量因素导致风险上升',
            '湿度风险': '湿度处于不利区间',
            '极端天气暴露': '存在极端天气触发因素',
            '个体易感性': '年龄与慢病这一项得分较高',
            '即时健康筛查': '即时状态筛查这一项得分较高',
            '社区脆弱性': '所在社区脆弱性较高',
            '社区病例负担': '近期社区病例负担偏高'
        }
        sorted_items = sorted(component_scores.items(), key=lambda x: float(x[1]), reverse=True)
        reasons = []
        for name, score in sorted_items[:4]:
            if float(score) < 40:
                continue
            reason = labels.get(name)
            if reason:
                reasons.append(reason)
        return reasons

    @staticmethod
    def _to_float(value, default=0.0):
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)

    @staticmethod
    def _clamp(value, lower, upper):
        return max(float(lower), min(float(upper), float(value)))

    @staticmethod
    def _bucket_three(score, low, high, labels):
        if score < low:
            return labels[0]
        if score < high:
            return labels[1]
        return labels[2]

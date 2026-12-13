# -*- coding: utf-8 -*-
"""
模块二：社区风险评估服务（改进版）

功能：
C1. 社区档案管理
C2. 脆弱性指数(VI)计算 - 使用可审计的线性指数
C3. 社区风险得分 & 地图生成
C4. Top N高风险社区清单
C5. 管控建议生成（医生端）

公式：
VI_c = 1 + a*老龄率 + b*慢病率 - d*绿地率 + ...

或使用回归模型：
log E[Y_{c,t}] = α + cb(Temp_t, lag) + s(time) + DOW + u_c + v_c · Heat_t
- u_c: 社区基线就诊水平差异
- v_c: 社区对高温（或寒冷）的额外敏感性（"天气脆弱性"）
"""
import hashlib
import json
import math
import os
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
from flask import current_app, has_app_context

from core.heat_inputs import daily_extremes, heat_ready, measurement, observed_temperature, verified_air, wind_speed_ms
from core.normalization import (
    compute_layer1_weather_hazard,
    compute_layer5_sys_prep,
    external_goalpost_normalize,
)


def _wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """将中国境内 WGS84 坐标转为高德 GCJ-02 展示坐标（仅用于地图叠加展示）。"""
    if not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271):
        return round(lon, 6), round(lat, 6)
    a = 6378245.0
    ee = 0.00669342162296594323

    def _transform_lat(x: float, y: float) -> float:
        ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
        ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
        ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
        return ret

    def _transform_lon(x: float, y: float) -> float:
        ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
        ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
        ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
        return ret

    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1.0 - ee * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((a * (1.0 - ee)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (a / sqrtmagic * math.cos(radlat) * math.pi)
    return round(lon + dlon, 6), round(lat + dlat, 6)


class CommunityRiskService:
    """社区风险评估服务"""

    # 这些字段全部参与风险、就诊增量或行动优先级计算。
    # 任一字段缺失时整个社区关闭计算，不用代理值补齐。
    REQUIRED_RISK_PROFILE_FIELDS = (
        'population',
        'elderly_ratio',
        'chronic_disease_ratio',
        'green_space_ratio',
        'heat_island_index',
        'medical_accessibility',
        'baseline_visits',
    )
    PROFILE_FIELD_LABELS = {
        'population': '人口',
        'elderly_ratio': '老龄率',
        'chronic_disease_ratio': '慢病率',
        'green_space_ratio': '绿地率',
        'heat_island_index': '热岛指数',
        'medical_accessibility': '医疗可达性',
        'baseline_visits': '实测基线门诊量',
    }
    
    def __init__(self, *, include_residents=True):
        # 匿名与游客请求不访问居民汇总，即使后续方法主动刷新，也不能扩大最初的读取范围。
        self._include_residents = include_residents is True
        # 风险分数归一化参数（使用“超额风险”避免全量顶格）
        self.excess_score_efold = self._read_float_env(
            'COMMUNITY_RISK_EXCESS_EFOLD',
            default=10.0,
            min_value=0.1
        )
        self.risk_level_thresholds = {
            'high': 75,
            'medium': 45
        }
        # VI权重参数（可审计、可调整）
        self.vi_weights = {
            'elderly_ratio': 1.5,      # 老龄率权重
            'chronic_disease_ratio': 1.8,  # 慢病率权重
            'green_space_ratio': -0.8,  # 绿地率权重（负向）
            'heat_island_index': 0.5,   # 热岛效应权重
            'medical_accessibility': -0.3  # 医疗可达性权重（负向）
        }
        
        # 社区敏感性参数（v_c）
        self.community_sensitivity = {}
        
        # 加载社区数据
        self._load_community_profiles()

    def _read_float_env(self, key, default, min_value=None):
        """读取浮点型环境变量并做基础范围保护。"""
        raw = os.getenv(key)
        if raw is None:
            value = float(default)
        else:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = float(default)
        if min_value is not None:
            value = max(float(min_value), value)
        return value

    @staticmethod
    def _finite_number(value):
        """转换有限浮点数；空值、布尔值和非有限数均视为无效。"""
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    def _profile_readiness(self, profile):
        """评估社区档案是否可参与风险计算。"""
        missing_fields = []
        invalid_fields = []

        for field_name in self.REQUIRED_RISK_PROFILE_FIELDS:
            raw_value = profile.get(field_name)
            if raw_value is None or raw_value == '':
                missing_fields.append(field_name)
                continue

            number = self._finite_number(raw_value)
            if number is None:
                invalid_fields.append(field_name)
                continue

            if field_name in {'population', 'baseline_visits'} and number <= 0:
                invalid_fields.append(field_name)
            elif field_name in {
                'elderly_ratio',
                'chronic_disease_ratio',
                'green_space_ratio',
                'heat_island_index',
                'medical_accessibility',
            } and not 0.0 <= number <= 1.0:
                invalid_fields.append(field_name)

        uses_proxy_values = bool(profile.get('uses_proxy_values'))
        # 旧档案有把病例条数写进人口列的历史。字段全满、村名一致都不能证明分母口径。
        unverified_population = profile.get('profile_source') == 'community_table' and (
            profile.get('population_verified') is not True
            or profile.get('resident_indicators_verified') is not True
        )
        ready = not (missing_fields or invalid_fields or uses_proxy_values or unverified_population)
        issue_labels = [
            self.PROFILE_FIELD_LABELS.get(field_name, field_name)
            for field_name in (*missing_fields, *invalid_fields)
        ]
        if uses_proxy_values:
            issue_labels.append('存在未核验代理值')
        if unverified_population:
            issue_labels.append('常住人口或居民指标来源未核验')

        if ready:
            message = '字段完整，可参与排名。'
            status = 'available'
        else:
            detail = '、'.join(issue_labels) if issue_labels else '关键字段未核验'
            message = f'数据不足，未参与排名：{detail}。'
            status = 'insufficient_vulnerability_data'

        return {
            'ready': ready,
            'status': status,
            'message': message,
            'missing_fields': missing_fields,
            'invalid_fields': invalid_fields,
            'uses_proxy_values': uses_proxy_values,
        }

    def _configured_coordinate(self, community_name):
        """只从运行时 GCJ-02 权威配置读取同名社区坐标。"""
        coords_map = {}
        if has_app_context():
            configured = current_app.config.get('COMMUNITY_COORDS_GCJ')
            if isinstance(configured, dict):
                coords_map = configured

        raw_coords = coords_map.get(community_name)
        if not isinstance(raw_coords, (list, tuple)) or len(raw_coords) != 2:
            return {
                'available': False,
                'longitude': None,
                'latitude': None,
                'source': None,
                'status': 'missing_in_config',
                'message': 'COMMUNITY_COORDS_GCJ 无同名有效坐标，未使用数据库坐标。',
            }

        longitude = self._finite_number(raw_coords[0])
        latitude = self._finite_number(raw_coords[1])
        if (
            longitude is None
            or latitude is None
            or not -180.0 <= longitude <= 180.0
            or not -90.0 <= latitude <= 90.0
        ):
            return {
                'available': False,
                'longitude': None,
                'latitude': None,
                'source': None,
                'status': 'invalid_config_coordinate',
                'message': 'COMMUNITY_COORDS_GCJ 同名坐标无效，未使用数据库坐标。',
            }

        return {
            'available': True,
            'longitude': longitude,
            'latitude': latitude,
            'source': 'config.COMMUNITY_COORDS_GCJ',
            'status': 'available',
            'message': '坐标来自 config.COMMUNITY_COORDS_GCJ 同名项。',
        }

    def _normalize_excess_risk(self, excess_risk_score):
        """把超额风险映射到0-100，避免线性缩放导致快速打满。"""
        try:
            excess = float(excess_risk_score)
        except (TypeError, ValueError):
            excess = 0.0
        if excess <= 0:
            return 0.0
        normalized = (1.0 - np.exp(-excess / self.excess_score_efold)) * 100.0
        return float(np.clip(normalized, 0.0, 100.0))

    def _extract_lag_temperatures(self, weather_data, current_temperature):
        """lag_start_day=0 含当天，1 从昨天起。缺测留空，绝不按删空后的首值推日期。"""
        from services.dlnm_risk_service import parse_dlnm_temperature

        start = weather_data.get('lag_start_day')
        if start is not None and (type(start) is not int or start not in (0, 1)):
            return None
        for key in ('lag_temperatures', 'temperature_lags', 'temperature_history', 'historical_temperatures'):
            values = weather_data.get(key)
            if not isinstance(values, (list, tuple)) or not values:
                continue
            lags = [parse_dlnm_temperature(value) for value in values]
            # 兼容未标起点的旧调用。首日缺测时保留当天槽，不能推断其后一天就是当天。
            if start is None:
                start = int(lags[0] is not None and abs(lags[0] - current_temperature) > 0.01)
            if start == 1:
                return [current_temperature, *lags]
            lags[0] = current_temperature
            return lags
        return None

    def _evaluate_macro_rr(self, weather_data, temperature):
        """只统计实际参与权重的槽位。累积曲线不应把输入的整串日值算作使用过。"""
        from services.dlnm_risk_service import get_dlnm_service

        lags = self._extract_lag_temperatures(weather_data, temperature)
        dlnm = get_dlnm_service()
        if not lags:
            rr, _ = dlnm.calculate_rr(temperature)
            return rr, 0
        rr, details = dlnm.calculate_rr(temperature, lag_temperatures=lags)
        if isinstance(details, dict) and 'lag_used_indices' in details:
            return rr, len(details['lag_used_indices'])
        # 兼容尚未返回实际索引的旧适配器。
        if isinstance(details, dict) and details.get('lag_weighting_applied') is False:
            return rr, 0
        return rr, sum(value is not None for value in lags)

    def _percentile_map(self, values_by_key):
        """计算每个键对应值的分位（0-100，含并列修正）。"""
        keys = list(values_by_key.keys())
        if not keys:
            return {}
        values = np.array([float(values_by_key[key]) for key in keys], dtype=float)
        result = {}
        for key, value in values_by_key.items():
            value = float(value)
            less_count = np.sum(values < value)
            equal_count = np.sum(values == value)
            percentile = (less_count + 0.5 * equal_count) / values.size * 100
            result[key] = float(np.clip(percentile, 0.0, 100.0))
        return result

    def _rr_with_ci(self, observed, expected):
        """Poisson近似 RR 与 95%CI。"""
        if expected is None or expected <= 0:
            return None, None, None

        observed = max(int(observed or 0), 0)
        expected = float(expected)
        if observed == 0:
            return 0.0, 0.0, 3.0 / expected

        rr = observed / expected
        se = 1.0 / math.sqrt(observed)
        ci_low = math.exp(math.log(max(rr, 1e-9)) - 1.96 * se)
        ci_high = math.exp(math.log(max(rr, 1e-9)) + 1.96 * se)
        return rr, ci_low, ci_high

    def _probability_rr_above_one(self, rr, observed):
        """近似计算 P(RR>1)，用于概率化表达。"""
        if rr is None:
            return 0.5
        observed = max(int(observed or 0), 0)
        if observed == 0:
            return 0.05
        rr = max(float(rr), 1e-9)
        se = 1.0 / math.sqrt(observed)
        z = math.log(rr) / se
        # 标准正态CDF
        return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))

    def _haversine_distance_m(self, coord_a, coord_b):
        """两点球面距离（米）。"""
        lon1, lat1 = coord_a
        lon2, lat2 = coord_b
        lon1 = math.radians(float(lon1))
        lat1 = math.radians(float(lat1))
        lon2 = math.radians(float(lon2))
        lat2 = math.radians(float(lat2))
        dlon = lon2 - lon1
        dlat = lat2 - lat1
        aa = (
            math.sin(dlat / 2) ** 2
            + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
        )
        return 2 * 6371000 * math.asin(math.sqrt(aa))

    def _compute_hotspot_stats(self, rows):
        """基于 Getis-Ord Gi* 思路给出热点显著性分类。"""
        for row in rows:
            if row.get('ranking_eligible') is not True:
                row['hotspot_z'] = None
                row['hotspot_p'] = None
                row['hotspot_category'] = '数据不足'
            elif not row.get('historical_component_available'):
                row['hotspot_z'] = None
                row['hotspot_p'] = None
                row['hotspot_category'] = '数据不足'
            elif row.get('coordinate_available') is not True:
                row['hotspot_z'] = None
                row['hotspot_p'] = None
                row['hotspot_category'] = '无坐标'
            else:
                row['hotspot_z'] = None
                row['hotspot_p'] = None
                row['hotspot_category'] = '样本不足'

        valid_rows = [
            row for row in rows
            if row.get('ranking_eligible') is True
            and row.get('coordinate_available') is True
            and row.get('historical_component_available')
            and (row.get('smoothed_sir') is not None or row.get('sir') is not None)
            and row.get('longitude') is not None and row.get('latitude') is not None
        ]
        if len(valid_rows) < 3:
            return

        coords = [(row['longitude'], row['latitude']) for row in valid_rows]
        values = []
        for row in valid_rows:
            value = row.get('smoothed_sir')
            if value is None:
                value = row.get('sir')
            values.append(float(value))
        values = np.array(values, dtype=float)

        mean_x = float(np.mean(values))
        std_x = float(np.std(values))
        if std_x <= 1e-9:
            for row in valid_rows:
                row['hotspot_z'] = 0.0
                row['hotspot_p'] = 1.0
                row['hotspot_category'] = '无显著'
            return

        nearest_distances = []
        for i, coord in enumerate(coords):
            dists = []
            for j, target in enumerate(coords):
                if i == j:
                    continue
                dists.append(self._haversine_distance_m(coord, target))
            if dists:
                nearest_distances.append(min(dists))
        if nearest_distances:
            neighbor_radius = float(np.median(nearest_distances) * 1.6)
        else:
            neighbor_radius = 1200.0
        neighbor_radius = max(300.0, min(neighbor_radius, 5000.0))

        n = len(valid_rows)
        for i, row in enumerate(valid_rows):
            weights = []
            for j, target in enumerate(coords):
                dist = self._haversine_distance_m(coords[i], target)
                weight = 1.0 if dist <= neighbor_radius else 0.0
                if i == j:
                    weight = 1.0
                weights.append(weight)

            if sum(weights) <= 1.0:
                # 防止孤立点导致 Gi* 不稳定：至少连接最近邻。
                nearest_j = None
                nearest_dist = None
                for j, target in enumerate(coords):
                    if i == j:
                        continue
                    dist = self._haversine_distance_m(coords[i], target)
                    if nearest_dist is None or dist < nearest_dist:
                        nearest_dist = dist
                        nearest_j = j
                if nearest_j is not None:
                    weights[nearest_j] = 1.0

            sum_w = float(sum(weights))
            sum_w2 = float(sum(weight * weight for weight in weights))
            denom_term = (n * sum_w2 - sum_w ** 2) / max(n - 1, 1)
            denom = std_x * math.sqrt(max(denom_term, 0.0))

            numerator = float(np.dot(weights, values) - mean_x * sum_w)
            z_score = numerator / denom if denom > 1e-9 else 0.0
            p_value = math.erfc(abs(z_score) / math.sqrt(2.0))

            if z_score >= 2.58:
                category = '热点(99%)'
            elif z_score >= 1.96:
                category = '热点(95%)'
            elif z_score <= -2.58:
                category = '冷点(99%)'
            elif z_score <= -1.96:
                category = '冷点(95%)'
            else:
                category = '无显著'

            row['hotspot_z'] = round(z_score, 3)
            row['hotspot_p'] = round(p_value, 4)
            row['hotspot_category'] = category

    def _to_four_level_bucket(self, score_value):
        """把0-100连续分数映射到 low/medium/high/very_high。"""
        score_value = float(np.clip(score_value, 0.0, 100.0))
        if score_value >= 75:
            return 'very_high'
        if score_value >= 55:
            return 'high'
        if score_value >= 35:
            return 'medium'
        return 'low'

    def _heatrisk_level_from_index(self, risk_index):
        """把项目综合风险指数映射为 0-4 档位。"""
        risk_index = float(np.clip(risk_index, 0.0, 100.0))
        if risk_index >= 80:
            level = 4
            label = '极高'
            color = '#7f1d1d'
        elif risk_index >= 60:
            level = 3
            label = '高'
            color = '#dc2626'
        elif risk_index >= 40:
            level = 2
            label = '中等'
            color = '#f59e0b'
        elif risk_index >= 20:
            level = 1
            label = '轻微'
            color = '#84cc16'
        else:
            level = 0
            label = '最小'
            color = '#16a34a'
        return level, label, color

    def _collect_medical_counts(self, end_date, window_days, disease_filter=''):
        """拉取窗口期社区病例计数，用于 SIR 与不确定性估计。"""
        window_days = max(1, int(window_days))
        start_date = end_date - timedelta(days=window_days - 1)
        summary = {
            'start_date': start_date,
            'end_date': end_date,
            'window_days': window_days,
            'counts_by_community': {},
            'matched_records': 0,
            'total_records': 0,
            'unmatched_records': 0
        }
        if not has_app_context():
            return None

        try:
            from sqlalchemy import func
            from core.db_models import MedicalRecord
            from core.time_utils import date_to_utc_start, date_to_utc_end
        except ImportError:
            return None

        query = MedicalRecord.query.filter(
            MedicalRecord.visit_time.isnot(None),
            MedicalRecord.visit_time >= date_to_utc_start(start_date),
            MedicalRecord.visit_time <= date_to_utc_end(end_date)
        )
        if disease_filter:
            query = query.filter(MedicalRecord.disease_category == disease_filter)

        # 数据库内先按原始社区字段聚合。COUNT(*) 保留空社区用于未匹配数核查。
        rows = query.with_entities(
            MedicalRecord.community, func.count()
        ).group_by(MedicalRecord.community).all()
        counts = {}
        total_records = 0
        matched_records = 0
        unmatched_records = 0

        for raw_community, size in rows:
            total_records += size
            community = (raw_community or '').strip()
            if not community or community not in self.community_profiles:
                unmatched_records += size
                continue
            counts[community] = counts.get(community, 0) + size
            matched_records += size

        summary['counts_by_community'] = counts
        summary['matched_records'] = matched_records
        summary['total_records'] = total_records
        summary['unmatched_records'] = unmatched_records
        return summary
    
    def _load_community_profiles(self):
        """加载社区档案数据。

        Community 表只提供档案索引，人口与居民指标另从同名、已核验的常住人口汇总读取。
        未连接资料、空表或查询失败时均保持空集。离线计算须显式提供输入。
        """
        self.community_profiles = {}
        if not has_app_context():
            self.community_profile_status = {
                'available': False,
                'code': 'no_registry',
                'source': None,
                'message': '未连接社区目录，无法核验居民汇总。',
            }
            return

        try:
            from services.health_risk_service import verified_resident_profile
            from core.db_models import Community

            from services.weather_alerts import safe_public_text

            # 旧表曾误收就诊记录数、自由文本位置和未校验的分值，只取社区索引。
            communities = Community.query.with_entities(Community.id, Community.name).all()
            if not communities:
                self.community_profile_status = {
                    'available': False,
                    'code': 'community_table_empty',
                    'source': 'community_table',
                    'message': 'Community 表暂无社区档案，本次不生成社区风险排名。',
                }
                return

            # 先组装局部结果。任一档案读取异常时整批保持为空，避免发布半套排名。
            loaded_profiles = {}
            for comm in communities:
                if not safe_public_text(comm.name) or comm.name != comm.name.strip():
                    continue
                coordinate = self._configured_coordinate(comm.name)
                residents = verified_resident_profile(comm.name) if self._include_residents else {}
                indicators = residents.get('indicators') or {}
                access = indicators.get('medical_accessibility')
                profile = {
                    'id': comm.id,
                    'name': comm.name,
                    'location': None,
                    # 地图坐标只接受运行时 GCJ-02 同名配置。
                    # Community 表坐标可能是其他坐标系，不在此处静默兜底。
                    'latitude': coordinate['latitude'],
                    'longitude': coordinate['longitude'],
                    'coordinate_available': coordinate['available'],
                    'coordinate_source': coordinate['source'],
                    'coordinate_status': coordinate['status'],
                    'coordinate_message': coordinate['message'],
                    'profile_source': 'community_table',
                    'population_verified': bool(residents),
                    'resident_indicators_verified': bool(indicators),
                    'population_as_of': residents.get('as_of'),
                    'population_available_at': residents.get('available_at'),
                    'population': residents.get('population'),
                    'elderly_ratio': indicators.get('elderly_ratio'),
                    'chronic_disease_ratio': indicators.get('chronic_disease_ratio'),
                    'medical_accessibility': access / 100 if access is not None else None,
                    'vulnerability_index': None,
                    'risk_level': None,
                    # 环境质量分与绿地率和热岛指数含义不同。现有汇总也未提供就诊基线。
                    'green_space_ratio': None,
                    'heat_island_index': None,
                    'baseline_visits': None,
                    'population_notice': None if residents else '旧档来源未核实，不能用作分母。',
                    'uses_proxy_values': False,
                }
                profile['profile_readiness'] = self._profile_readiness(profile)
                loaded_profiles[comm.name] = profile

            self.community_profiles = loaded_profiles
            eligible_count = sum(
                1 for profile in loaded_profiles.values()
                if profile['profile_readiness']['ready']
            )
            if eligible_count:
                status_code = 'available'
                status_message = (
                    f'已加载 {len(loaded_profiles)} 个社区档案，'
                    f'{eligible_count} 个字段完整并参与排名。'
                )
            else:
                status_code = 'insufficient_vulnerability_data'
                status_message = (
                    f'已加载 {len(loaded_profiles)} 个社区档案，'
                    '但均缺少关键脆弱性或实测基线字段，未参与排名。'
                )
            self.community_profile_status = {
                'available': eligible_count > 0,
                'code': status_code,
                'source': 'community_table',
                'message': status_message,
                'total_count': len(loaded_profiles),
                'eligible_count': eligible_count,
            }
        except Exception:
            self.community_profiles = {}
            self.community_profile_status = {
                'available': False,
                'code': 'community_query_failed',
                'source': 'community_table',
                'message': 'Community 表当前无法读取，本次不生成社区风险排名。',
            }
            current_app.logger.exception('Community 表查询或档案加载失败')
    
    def calculate_vulnerability_index(self, community_data):
        """
        计算社区脆弱性指数 (Vulnerability Index)
        
        公式: VI_c = 1 + a*老龄率 + b*慢病率 - d*绿地率 + e*热岛指数 - f*医疗可达性
        
        参数:
        - community_data: 社区数据字典
        
        返回:
        - vi: 脆弱性指数（>1表示比平均更脆弱）
        - breakdown: 各因子贡献分解
        """
        readiness = self._profile_readiness(community_data)
        if not readiness['ready']:
            return {
                'vulnerability_index': None,
                'level': '数据不足',
                'color': 'secondary',
                'breakdown': {},
                'interpretation': readiness['message'],
                'ranking_eligible': False,
                'data_status': readiness['status'],
                'data_message': readiness['message'],
                'missing_fields': readiness['missing_fields'],
                'invalid_fields': readiness['invalid_fields'],
                'uses_proxy_values': readiness['uses_proxy_values'],
            }

        # 通过完整性门后只使用实际字段，不含默认值。
        elderly_ratio = float(community_data['elderly_ratio'])
        chronic_ratio = float(community_data['chronic_disease_ratio'])
        green_ratio = float(community_data['green_space_ratio'])
        heat_island = float(community_data['heat_island_index'])
        medical_access = float(community_data['medical_accessibility'])
        
        # 计算各因子贡献
        breakdown = {
            'elderly_contribution': self.vi_weights['elderly_ratio'] * elderly_ratio,
            'chronic_contribution': self.vi_weights['chronic_disease_ratio'] * chronic_ratio,
            'green_contribution': self.vi_weights['green_space_ratio'] * green_ratio,
            'heat_island_contribution': self.vi_weights['heat_island_index'] * heat_island,
            'medical_contribution': self.vi_weights['medical_accessibility'] * medical_access
        }
        
        # 计算VI
        vi = 1.0
        for contribution in breakdown.values():
            vi += contribution
        
        # 确保VI >= 0.5
        vi = max(0.5, vi)
        
        # 确定脆弱性等级
        if vi >= 1.5:
            level = '高脆弱性'
            color = 'danger'
        elif vi >= 1.2:
            level = '中脆弱性'
            color = 'warning'
        else:
            level = '低脆弱性'
            color = 'success'
        
        return {
            'vulnerability_index': round(vi, 3),
            'level': level,
            'color': color,
            'breakdown': breakdown,
            'ranking_eligible': True,
            'data_status': 'available',
            'data_message': '字段完整，可参与排名。',
            'missing_fields': [],
            'invalid_fields': [],
            'uses_proxy_values': False,
            'interpretation': f'该社区脆弱性指数为{vi:.2f}，{level}。'
                            f'主要因素：老龄率贡献{breakdown["elderly_contribution"]:.2f}，'
                            f'慢病率贡献{breakdown["chronic_contribution"]:.2f}'
        }
    
    def calculate_community_risk_score(
        self,
        community_name,
        weather_rr,
        target_date=None,
        *,
        decouple_vi_from_hazard=False,
        independent_hazard=None,
    ):
        """
        计算社区风险得分

        公式: RiskScore_c(t) = MacroRR(t) × VI_c × BaselineRate_c

        参数:
        - community_name: 社区名称
        - weather_rr: 宏观天气相对风险
        - target_date: 目标日期
        - decouple_vi_from_hazard: 为 True 时从天气危险度项剥离 VI，防止与 SVI 重复计权

        返回:
        - risk_score: 风险得分
        - details: 详细信息
        """
        if community_name not in self.community_profiles:
            return {'error': f'社区 {community_name} 未找到'}

        profile = self.community_profiles[community_name]

        # 计算VI
        vi_result = self.calculate_vulnerability_index(profile)
        weather_rr = self._finite_number(weather_rr)
        if weather_rr is not None and weather_rr <= 0:
            weather_rr = None
        hazard = self._finite_number(independent_hazard)
        if (vi_result.get('ranking_eligible') and weather_rr is None
                and not (decouple_vi_from_hazard and hazard is not None and 0 <= hazard <= 1)):
            vi_result = {
                **vi_result, 'ranking_eligible': False,
                'data_status': 'weather_hazard_unavailable',
                'data_message': '缺少适用的天气与模型依据，暂不打分。',
            }
        if not vi_result.get('ranking_eligible'):
            return {
                'community': community_name,
                'ranking_eligible': False,
                'data_status': vi_result.get('data_status', 'insufficient_vulnerability_data'),
                'data_message': vi_result.get('data_message', '数据不足，未参与排名。'),
                'missing_fields': vi_result.get('missing_fields', []),
                'invalid_fields': vi_result.get('invalid_fields', []),
                'uses_proxy_values': vi_result.get('uses_proxy_values', False),
                'risk_score': None,
                'normalized_score': None,
                'risk_level': '数据不足',
                'color': 'secondary',
                'components': {
                    'weather_rr': None,
                    'vulnerability_index': None,
                    'baseline_rate': None,
                    'excess_risk_score': None,
                },
                'hazard_formula': None,
                'vi_details': vi_result,
                'population': profile.get('population'),
                'elderly_ratio': profile.get('elderly_ratio'),
                'chronic_disease_ratio': profile.get('chronic_disease_ratio'),
                'expected_excess_visits': None,
            }
        vi = vi_result['vulnerability_index']

        # 基线门诊量已通过完整性门，只读取实测值。
        baseline_rate = float(profile['baseline_visits'])

        if weather_rr is None:
            # 曲线范围外仍有独立天气证据。可比较行动准备，不能推断门诊量。
            risk_score = excess_risk_score = expected_excess_visits = None
            normalized_score = 100.0 * hazard
            hazard_formula = {
                'expression': 'Hazard=100×H_t',
                'weather_rr': None, 'vi': 1.0, 'baseline_visits': None,
                'excess': None, 'efold': None, 'hazard': normalized_score, 'H_t': hazard,
            }
        else:
            # 在模式 A 正交轨道中将 VI 从天气危险度剥离（hazard_vi=1.0），避免与 SVI 重复计权。
            hazard_vi = 1.0 if decouple_vi_from_hazard else vi
            risk_score = weather_rr * vi * baseline_rate
            excess_risk_score = max(weather_rr - 1.0, 0.0) * hazard_vi * baseline_rate
            expected_excess_visits = max(weather_rr - 1.0, 0.0) * vi * baseline_rate

            # 标准化到0-100（超额风险映射，保留跨天可比性）
            normalized_score = self._normalize_excess_risk(excess_risk_score)

            # 保留本次计算使用的原始浮点值，供 API 使用者独立回算。
            hazard_formula = {
                'expression': (
                    'Excess=max(WeatherRR-1,0)×VI×BaselineVisits; '
                    'Hazard=clip((1-exp(-Excess/Efold))×100,0,100)'
                ),
                'weather_rr': weather_rr,
                'vi': hazard_vi,
                'baseline_visits': baseline_rate,
                'excess': excess_risk_score,
                'efold': self.excess_score_efold,
                'hazard': normalized_score,
            }

        # 确定风险等级
        if normalized_score >= self.risk_level_thresholds['high']:
            risk_level = '高风险'
            color = 'danger'
        elif normalized_score >= self.risk_level_thresholds['medium']:
            risk_level = '中风险'
            color = 'warning'
        else:
            risk_level = '低风险'
            color = 'success'

        return {
            'community': community_name,
            'ranking_eligible': True,
            'data_status': 'available',
            'data_message': '字段完整，已参与排名。',
            'missing_fields': [],
            'invalid_fields': [],
            'uses_proxy_values': False,
            'risk_score': round(risk_score, 2) if risk_score is not None else None,
            'normalized_score': round(normalized_score, 1),
            'risk_level': risk_level,
            'color': color,
            'components': {
                'weather_rr': round(weather_rr, 3) if weather_rr is not None else None,
                'vulnerability_index': vi,
                'baseline_rate': baseline_rate,
                'excess_risk_score': round(excess_risk_score, 2) if excess_risk_score is not None else None
            },
            'hazard_formula': hazard_formula,
            'vi_details': vi_result,
            'population': profile['population'],
            'elderly_ratio': profile['elderly_ratio'],
            'chronic_disease_ratio': profile['chronic_disease_ratio'],
            'expected_excess_visits': round(expected_excess_visits, 1) if expected_excess_visits is not None else None
        }

    @staticmethod
    def _exploratory_omitted_fields(evidence_metadata):
        """合并证据模块与完整画像门中统一省略的字段说明。"""
        omitted_by_field = {}
        for item in evidence_metadata.get('omitted_fields', []):
            if not isinstance(item, dict):
                continue
            field_name = item.get('field')
            if field_name:
                omitted_by_field[field_name] = dict(item)

        additional_fields = (
            (
                'green_space_ratio',
                'ESA 树木覆盖类别与社区总绿地率口径不同，本次只使用 tree_cover_pct。',
            ),
            (
                'heat_island_index',
                'NASA 历史夏季地表温度与社区热岛指数口径不同，本次只使用 q3_lst_c_mean。',
            ),
            (
                'medical_accessibility',
                '缺少同口径、可追溯的 16 社区共同医疗可达性来源。',
            ),
        )
        for field_name, reason in additional_fields:
            omitted_by_field.setdefault(field_name, {
                'field': field_name,
                'reason': reason,
            })

        field_order = (
            'population',
            'elderly_ratio',
            'chronic_disease_ratio',
            'green_space_ratio',
            'heat_island_index',
            'medical_accessibility',
            'baseline_visits',
            'medical_records',
            'vulnerability_index',
            'risk_level',
        )
        ordered = [
            omitted_by_field[field_name]
            for field_name in field_order
            if field_name in omitted_by_field
        ]
        ordered.extend(
            item for field_name, item in omitted_by_field.items()
            if field_name not in field_order
        )
        return ordered

    def _exploratory_community_names(self):
        """从项目规范坐标中取得可做公开空间筛查的社区名。"""
        if not has_app_context():
            return []

        from config import CITY_LOCATION_MAP

        configured_coords = current_app.config.get('COMMUNITY_COORDS_GCJ') or {}
        configured_names = list(configured_coords) if isinstance(configured_coords, dict) else []
        profile_names = list(self.community_profiles) if isinstance(self.community_profiles, dict) else []
        candidates = configured_names or profile_names
        return [name for name in candidates if name in CITY_LOCATION_MAP]

    def get_ranking_input_signature(self):
        """生成社区画像、坐标和冻结 GIS 证据共同输入指纹。"""
        if has_app_context():
            self._load_community_profiles()

        from pathlib import Path
        from config import CITY_LOCATION_MAP
        from services.community_vulnerability_evidence import (
            DEFAULT_PUBLIC_FACILITIES_PATH,
            DEFAULT_SPATIAL_FUSION_PATH,
            RANKING_METHOD_VERSION,
            get_evidence_bundle_sha256,
        )

        def _optional_file_sha256(path: Path) -> str | None:
            try:
                return hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                return None

        configured_coords = (
            current_app.config.get('COMMUNITY_COORDS_GCJ')
            if has_app_context()
            else {}
        ) or {}
        profile_fields = self.REQUIRED_RISK_PROFILE_FIELDS + (
            'profile_source', 'population_verified', 'resident_indicators_verified',
            'population_as_of', 'population_available_at',
            'vulnerability_index',
            'risk_level',
        )
        profiles = []
        for name in sorted(self.community_profiles):
            profile = self.community_profiles[name]
            profiles.append({
                'name': name,
                **{field: profile.get(field) for field in profile_fields},
            })

        exploratory_communities = self._exploratory_community_names()
        signature_payload = {
            'profiles': profiles,
            'exploratory_communities': exploratory_communities,
            'evidence_coordinates_wgs84': {
                name: CITY_LOCATION_MAP.get(name)
                for name in exploratory_communities
            },
            'display_coordinates': {
                str(name): configured_coords[name]
                for name in sorted(configured_coords)
            } if isinstance(configured_coords, dict) else {},
            'ranking_method_version': RANKING_METHOD_VERSION,
            'evidence_bundle_sha256': get_evidence_bundle_sha256(),
            'spatial_fusion_sha256': _optional_file_sha256(DEFAULT_SPATIAL_FUSION_PATH),
            'public_facilities_sha256': _optional_file_sha256(DEFAULT_PUBLIC_FACILITIES_PATH),
        }
        encoded = json.dumps(
            signature_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(',', ':'),
            default=str,
        ).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()

    def generate_exploratory_geospatial_screening(
        self,
        *,
        target_date=None,
        window_days=30,
        disease_filter='',
    ):
        """在实时天气不可用时独立生成冻结公开 GIS 筛查。"""
        if has_app_context():
            self._load_community_profiles()

        try:
            from core.time_utils import today_local
        except Exception:
            today_local = lambda: datetime.now().date()  # noqa: E731

        if target_date is None:
            target_date = today_local()
        try:
            normalized_window_days = max(7, min(int(window_days or 30), 120))
        except (TypeError, ValueError):
            normalized_window_days = 30

        return self._build_exploratory_geospatial_screening_result(
            temperature=None,
            macro_rr=None,
            lag_count=0,
            target_date=target_date,
            window_days=normalized_window_days,
            disease_filter=disease_filter,
        )

    def _build_exploratory_geospatial_screening_result(
        self,
        *,
        temperature,
        macro_rr,
        lag_count,
        target_date,
        window_days,
        disease_filter,
    ):
        """在完整画像无人过门时，尝试构建公开 GIS 探索性筛查结果。"""
        community_names = self._exploratory_community_names()
        if not community_names:
            return None

        from services.community_vulnerability_evidence import (
            RANKING_MODE,
            build_exploratory_rankings,
        )

        evidence_result = build_exploratory_rankings(community_names)
        ranking_status = evidence_result.get('status')
        evidence_rankings = evidence_result.get('rankings')
        evidence_metadata = evidence_result.get('metadata') or {}
        weather_context_available = (
            self._finite_number(temperature) is not None
            and self._finite_number(macro_rr) is not None
        )
        if ranking_status not in {'available', 'partial'} or not evidence_rankings:
            reason = evidence_metadata.get('reason') or '冻结公开 GIS 证据当前不可用。'
            requested_count = int(
                evidence_metadata.get('requested_community_count')
                or len(community_names)
            )
            omitted_field_details = self._exploratory_omitted_fields(evidence_metadata)
            methodology = [
                f'探索性社区空间筛查暂不可用：{reason}',
                '当前没有使用旧代理值、哈希生成字段或数据库默认值恢复排名。',
                (
                    '正式健康风险、预计额外就诊、O/E、SIR、Gi*、Impact×Likelihood '
                    '与医疗资源建议继续保持关闭。'
                ),
            ]
            ranking_metadata = dict(evidence_metadata)
            ranking_metadata.update({
                'ranking_mode': RANKING_MODE,
                'status': 'unavailable',
                'methodology': methodology,
                'omitted_fields': omitted_field_details,
                'clinical_outputs_enabled': False,
                'weather_used_in_ranking': False,
                'weather_context_available': weather_context_available,
                'request_filters_used': False,
                'full_profile_ranked_count': 0,
            })
            return {
                'data_available': False,
                'data_status': {
                    'available': False,
                    'code': 'exploratory_geospatial_screening_unavailable',
                    'source': 'frozen_public_gis_bundle',
                    'message': reason,
                },
                'ranking_mode': RANKING_MODE,
                'ranking_status': 'unavailable',
                'ranking_metadata': ranking_metadata,
                'map_data': {
                    'type': 'FeatureCollection',
                    'features': [],
                    'unmapped_communities': list(community_names),
                },
                'rankings': [],
                'summary': {
                    'data_available': False,
                    'data_status': 'exploratory_geospatial_screening_unavailable',
                    'data_message': reason,
                    'ranking_mode': RANKING_MODE,
                    'ranking_status': 'unavailable',
                    'ranking_eligible_communities': 0,
                    'ranking_excluded_communities': requested_count,
                    'ranking_unique_cells': 0,
                    'total_communities': requested_count,
                    'ranked_communities': 0,
                    'unranked_communities': requested_count,
                    'missing_coordinate_count': 0,
                    'high_risk_count': None,
                    'medium_risk_count': None,
                    'low_risk_count': None,
                    'total_expected_excess': None,
                    'analysis_date': str(target_date),
                    'window_days': None,
                    'disease_filter': '',
                    'requested_window_days': window_days,
                    'requested_disease_filter': disease_filter or '',
                    'request_filters_used': False,
                    'historical_component_available': False,
                    'risk_weights': {},
                    'screening_level_counts': {},
                    'used_evidence_fields': [],
                    'omitted_fields': [
                        item['field'] for item in omitted_field_details
                    ],
                },
                'macro_weather': {
                    'available': weather_context_available,
                    'temperature': temperature if weather_context_available else None,
                    'rr': round(float(macro_rr), 3) if weather_context_available else None,
                    'lag_temperatures_used': (
                        lag_count if weather_context_available else 0
                    ),
                    'used_in_ranking': False,
                    'role': 'context_only' if weather_context_available else 'unavailable',
                },
                'impact_likelihood_matrix': {
                    'data_available': False,
                    'impact_levels': [],
                    'likelihood_levels': [],
                    'counts': {},
                },
                'layers': {
                    'risk_index': [],
                    'vulnerability': [],
                    'uncertainty': [],
                    'hotspot': [],
                },
                'equity_stratification': {
                    'quartiles': [],
                    'priority_communities': [],
                },
                'methodology': methodology,
                'management_suggestions': [],
            }

        ranking_metadata = dict(evidence_metadata)
        omitted_field_details = self._exploratory_omitted_fields(evidence_metadata)
        omitted_field_names = [item['field'] for item in omitted_field_details]
        eligible_count = len(evidence_rankings)
        requested_count = int(
            ranking_metadata.get('requested_community_count')
            or len(self.community_profiles)
        )
        excluded_count = int(
            ranking_metadata.get('excluded_community_count')
            or max(requested_count - eligible_count, 0)
        )

        data_message = (
            f'{eligible_count} 个社区共用 {ranking_metadata["unique_cell_count"]} 个网格。'
            '社区筛查按老年人口占比、夏季白天地表温度、低树木覆盖等权比较。'
            '也可切换到全县占比图和估计量图，查看同一格在两图中的分值。'
        )
        if excluded_count:
            data_message += f' {excluded_count} 个社区因空间证据不完整未进入筛查。'

        boundary_disclaimer = '约 1 km 网格只供历史筛查，不能判断个人健康或实际路程'
        reference_notice = '公共参考点，只核对了位置，不代表服务能力。'
        raw_facilities_meta = evidence_metadata.get('public_facilities') or {}
        facility_display_rows = []
        for fac in raw_facilities_meta.get('facilities') or []:
            if not isinstance(fac, dict) or fac.get('coordinate_verified') is not True:
                continue
            lon_wgs = self._finite_number(fac.get('lon'))
            lat_wgs = self._finite_number(fac.get('lat'))
            if (lon_wgs is None or lat_wgs is None or
                    not -180 <= lon_wgs <= 180 or not -90 <= lat_wgs <= 90):
                continue
            lon_gcj, lat_gcj = _wgs84_to_gcj02(lon_wgs, lat_wgs)
            facility_display_rows.append({
                'id': fac.get('id'),
                'name': fac.get('name'),
                'facility_type': fac.get('facility_type'),
                'township': fac.get('township'),
                'lon_wgs84': lon_wgs,
                'lat_wgs84': lat_wgs,
                'lon_gcj02': lon_gcj,
                'lat_gcj02': lat_gcj,
                'capacity_tier': fac.get('capacity_tier'),
                'capacity_weight': fac.get('capacity_weight'),
                'source': fac.get('source'),
                'coordinate_verified': True,
                'cell_id': fac.get('cell_id'),
                'public_facility_notice': reference_notice,
            })

        public_facilities_summary = {
            **dict(raw_facilities_meta),
            'facility_count': raw_facilities_meta.get('facility_count'),
            'verified_facility_count': len(facility_display_rows),
            'facilities': facility_display_rows,
            'notice': reference_notice,
        }

        methodology_details = evidence_metadata.get('methodology')
        methodology = [
            data_message,
            boundary_disclaimer + '。',
            (
                '筛查得分=(老年人口模型化比例分位+历史夏季地表温度分位+'
                '低树木覆盖分位)/3；各主题使用同一批证据完整社区作参照。'
            ),
            (
                '两图的昼夜地表温度合占 40%，建成覆盖与低树木覆盖合占 20%。'
                '另外 40% 分别用 ASPECT 2020 年 65 岁及以上模型占比或估计量档。'
                '估计量分为 0 至 20 档，0 档可包含很小的估计量。'
            ),
            (
                '水面占比达到 50% 的网格暂缓比较。水面温差试算尚未验证。'
                '七个公共参考点的格心连线仅作供需对照，人口密度代理只用于 E2SFCA。'
                '这些辅助结果不计入两图。'
            ),
            (
                '社区证据落格使用 CITY_LOCATION_MAP 的 WGS84 点与原生 MODIS Polygon '
                '包含判定；网页显示继续使用 config.COMMUNITY_COORDS_GCJ。'
            ),
            '相同未四舍五入得分使用 dense rank 并列名次；共享同一约 1 km 网格的社区保留为并列行。',
            'Q3 观测覆盖率是必需的证据质量字段，仅用于展示，不进入综合分。',
            (
                '人口、数据库老龄率、慢病率、社区绿地率、热岛指数、医疗可达性、'
                '实测门诊基线与病历记录统一省略，不进入本次筛查。'
            ),
            (
                '本模式只提供社区间探索性筛查顺序；临床健康风险、预计额外就诊、'
                'O/E、SIR、Gi*、Impact×Likelihood 与医疗资源建议均保持关闭。'
            ),
        ]
        ranking_metadata.update({
            'ranking_mode': RANKING_MODE,
            'status': ranking_status,
            'boundary_disclaimer': boundary_disclaimer,
            'public_facilities': public_facilities_summary,
            'methodology_details': (
                dict(methodology_details)
                if isinstance(methodology_details, dict)
                else methodology_details
            ),
            'methodology': methodology,
            'omitted_fields': omitted_field_details,
            'clinical_outputs_enabled': False,
            'weather_used_in_ranking': False,
            'weather_context_available': weather_context_available,
            'request_filters_used': False,
            'full_profile_ranked_count': 0,
        })

        fusion_row_keys = (
            'comparison_status', 'night_lst_c', 'night_dates', 'paired_dates',
            'heat01', 'surface01', 'share01', 'amount01', 'age65_amount_band',
            'population_source', 'permanent_water_pct', 'reachable', 'access_mode',
            'lst_water_adjusted_c',
            'poyang_shoreline_flag',
            'built_up_pct',
            'nearest_facility_id',
            'nearest_facility_name',
            'nearest_facility_drive_min',
            'nearest_facility_ebike_min',
            'nearest_facility_walk_min',
            'network_distance_km',
            'euclidean_distance_km',
            'detour_ratio',
            'e2sfca_score',
            'hvi_intensity_score',
            'risk_burden_score',
            'hvi_intensity_rank',
            'hvi_intensity_rank_label',
            'risk_burden_rank',
            'risk_burden_rank_label',
            'hvi_intensity_rank_within_16',
            'risk_burden_rank_within_16',
            'hvi_intensity_rank_county',
            'risk_burden_rank_county',
            'pop_count_is_proxy',
            'population_density_proxy',
            'dual_axis_profile',
            'dual_axis_interpretation',
            'dual_axis_rank_gap',
        )

        rankings = []
        for evidence_row in evidence_rankings:
            community = evidence_row['community']
            coordinate = self._configured_coordinate(community)
            row = dict(evidence_row)
            row.update({
                'ranking_mode': RANKING_MODE,
                'ranking_eligible': True,
                'data_status': 'exploratory_geospatial_screening',
                'data_message': '共同公开 GIS 证据完整，已参与探索性筛查。',
                'missing_fields': [],
                'invalid_fields': [],
                'omitted_fields': list(omitted_field_names),
                'omitted_field_details': [dict(item) for item in omitted_field_details],
                'uses_proxy_values': False,
                'uses_modelled_geospatial_values': True,
                'latitude': coordinate['latitude'],
                'longitude': coordinate['longitude'],
                'coordinate_available': coordinate['available'],
                'coordinate_source': coordinate['source'],
                'coordinate_status': coordinate['status'],
                'coordinate_message': coordinate['message'],
                'risk_score': None,
                'risk_level': None,
                'population': None,
                'elderly_ratio': None,
                'chronic_disease_ratio': None,
                'vulnerability_index': None,
                'expected_excess_visits': None,
                'relative_index': None,
                'percentile_rank': None,
                'risk_index': None,
                'weather_hazard_score': None,
                'historical_component_available': False,
                'burden_percentile': None,
                'uncertainty_penalty': None,
                'risk_weights': {},
                'risk_contributions': {},
                'hazard_formula': None,
                'heatrisk_level': None,
                'heatrisk_label': None,
                'heatrisk_color': None,
                'svi_percentile': None,
                'theme_scores': {},
                'observed_cases': None,
                'expected_cases': None,
                'sir': None,
                'ci_low': None,
                'ci_high': None,
                'smoothed_sir': None,
                'probability_exceed_baseline': None,
                'certainty': 'unavailable',
                'uncertainty_index': None,
                'hotspot_category': None,
                'hotspot_z': None,
                'hotspot_p': None,
                'impact_bucket': None,
                'likelihood_bucket': None,
                'matrix_score': None,
                'equity_stratum': None,
            })
            rankings.append(row)

        geojson_features = []
        for row in rankings:
            if row.get('coordinate_available') is not True:
                continue
            props = {
                'name': row['community'],
                'ranking_mode': RANKING_MODE,
                'rank': row['rank'],
                'rank_label': row['rank_label'],
                'is_tied': row['is_tied'],
                'tie_count': row['tie_count'],
                'screening_score': row['screening_score'],
                'screening_level': row['screening_level'],
                'screening_label': row['screening_label'],
                'screening_color': row['screening_color'],
                'cell_id': row['cell_id'],
                'raw_values': dict(row['raw_values']),
            }
            for fkey in fusion_row_keys:
                if fkey in row:
                    props[fkey] = row[fkey]
            geojson_features.append({
                'type': 'Feature',
                'geometry': {
                    'type': 'Point',
                    'coordinates': [row['longitude'], row['latitude']],
                },
                'properties': props,
            })

        q3_coverage_values = [
            float(row['raw_values']['q3_coverage_pct'])
            for row in rankings
        ]
        screening_level_counts = {}
        for row in rankings:
            level = row['screening_level']
            screening_level_counts[level] = screening_level_counts.get(level, 0) + 1

        hvi_scores = [
            float(row['hvi_intensity_score'])
            for row in rankings
            if self._finite_number(row.get('hvi_intensity_score')) is not None
        ]
        burden_scores = [
            float(row['risk_burden_score'])
            for row in rankings
            if self._finite_number(row.get('risk_burden_score')) is not None
        ]
        dual_axis_summary = evidence_metadata.get('dual_axis_summary') or {}
        loo_summary = evidence_metadata.get('leave_one_out_rank_stability') or {}

        summary = {
            'data_available': True,
            'data_status': 'exploratory_geospatial_screening',
            'data_message': data_message,
            'ranking_mode': RANKING_MODE,
            'ranking_status': ranking_status,
            'ranking_method_version': ranking_metadata.get('method_version'),
            'ranking_eligible_communities': eligible_count,
            'ranking_excluded_communities': excluded_count,
            'ranking_unique_cells': ranking_metadata.get('unique_cell_count', 0),
            'total_communities': requested_count,
            'ranked_communities': eligible_count,
            'unranked_communities': excluded_count,
            'missing_coordinate_count': sum(
                1 for row in rankings if row.get('coordinate_available') is not True
            ),
            'ranked_missing_coordinate_count': sum(
                1 for row in rankings if row.get('coordinate_available') is not True
            ),
            'high_risk_count': None,
            'medium_risk_count': None,
            'low_risk_count': None,
            'total_expected_excess': None,
            'analysis_date': str(target_date),
            'window_days': None,
            'disease_filter': '',
            'requested_window_days': window_days,
            'requested_disease_filter': disease_filter or '',
            'request_filters_used': False,
            'matched_records': None,
            'total_records': None,
            'unmatched_records': None,
            'excluded_incomplete_profile_records': None,
            'historical_component_available': False,
            'risk_weights': {},
            'data_coverage_ratio': None,
            'evidence_coverage_ratio': round(eligible_count / requested_count, 4),
            'baseline_rate_per_person_day': None,
            'median_uncertainty_index': None,
            'heatrisk_counts': {},
            'hotspot_counts': {},
            'equity_priority_count': None,
            'screening_level_counts': screening_level_counts,
            'q3_coverage_median_pct': round(float(np.median(q3_coverage_values)), 2),
            'used_evidence_fields': list(
                ranking_metadata.get('required_evidence_fields', [])
            ),
            'omitted_fields': list(omitted_field_names),
            'pop_count_is_proxy': True,
            'boundary_disclaimer': boundary_disclaimer,
            'dual_axis_spearman_rho': dual_axis_summary.get('dual_axis_spearman_rho'),
            'hvi_intensity_max': round(max(hvi_scores), 2) if hvi_scores else None,
            'risk_burden_max': round(max(burden_scores), 2) if burden_scores else None,
            'poyang_shoreline_communities': sum(
                1 for row in rankings if row.get('poyang_shoreline_flag') is True
            ),
            'verified_public_facility_count': len(facility_display_rows),
            'leave_one_out_min_hvi_rho': loo_summary.get('min_hvi_intensity_spearman_rho'),
            'leave_one_out_min_burden_rho': loo_summary.get('min_risk_burden_spearman_rho'),
        }

        # 保留所有候选社区的可见性；证据不足的社区以灰色未排名行展示原因。
        for excluded in evidence_metadata.get('excluded_communities') or []:
            community = excluded.get('community')
            if not community:
                continue
            coordinate = self._configured_coordinate(community)
            rankings.append({
                'community': community,
                'ranking_mode': RANKING_MODE,
                'ranking_eligible': False,
                'data_status': 'exploratory_evidence_incomplete',
                'data_message': excluded.get('reason') or '共同空间证据不完整。',
                'reason_code': excluded.get('reason_code'),
                'missing_fields': [],
                'invalid_fields': list(excluded.get('invalid_fields') or []),
                'omitted_fields': list(omitted_field_names),
                'omitted_field_details': [dict(item) for item in omitted_field_details],
                'uses_proxy_values': False,
                'uses_modelled_geospatial_values': True,
                'latitude': coordinate['latitude'],
                'longitude': coordinate['longitude'],
                'coordinate_available': coordinate['available'],
                'coordinate_source': coordinate['source'],
                'coordinate_status': coordinate['status'],
                'coordinate_message': coordinate['message'],
                'rank': None,
                'rank_label': '未进入筛查',
                'is_tied': False,
                'tie_count': 0,
                'screening_score': None,
                'screening_level': None,
                'screening_label': '证据不足',
                'screening_color': '#94a3b8',
                'cell_id': excluded.get('cell_id'),
                'raw_values': {},
                'theme_percentiles': {},
                **dict.fromkeys(fusion_row_keys),
                'comparison_status': (
                    excluded.get('reason_code')
                    if excluded.get('reason_code') in ('water_review', 'no_population')
                    else None
                ),
                'hvi_intensity_rank_label': '未进入筛查',
                'risk_burden_rank_label': '未进入筛查',
                'pop_count_is_proxy': True,
                'risk_score': None,
                'risk_level': None,
                'population': None,
                'elderly_ratio': None,
                'chronic_disease_ratio': None,
                'vulnerability_index': None,
                'expected_excess_visits': None,
                'risk_index': None,
                'weather_hazard_score': None,
                'observed_cases': None,
                'expected_cases': None,
                'sir': None,
                'ci_low': None,
                'ci_high': None,
                'smoothed_sir': None,
                'probability_exceed_baseline': None,
                'uncertainty_index': None,
                'hotspot_category': None,
                'matrix_score': None,
            })

        return {
            'data_available': True,
            'data_status': {
                'available': True,
                'code': 'exploratory_geospatial_screening',
                'source': 'frozen_public_gis_bundle',
                'message': data_message,
            },
            'ranking_mode': RANKING_MODE,
            'ranking_status': ranking_status,
            'ranking_metadata': ranking_metadata,
            'map_data': {
                'type': 'FeatureCollection',
                'features': geojson_features,
                'public_facilities': facility_display_rows,
                'unmapped_communities': [
                    row['community']
                    for row in rankings
                    if row.get('coordinate_available') is not True
                ],
            },
            'rankings': rankings,
            'summary': summary,
            'macro_weather': {
                'available': weather_context_available,
                'temperature': temperature if weather_context_available else None,
                'rr': round(float(macro_rr), 3) if weather_context_available else None,
                'lag_temperatures_used': (
                    lag_count if weather_context_available else 0
                ),
                'used_in_ranking': False,
                'role': 'context_only' if weather_context_available else 'unavailable',
            },
            'impact_likelihood_matrix': {
                'data_available': False,
                'impact_levels': [],
                'likelihood_levels': [],
                'counts': {},
            },
            'layers': {
                'screening_score': [
                    {'community': row['community'], 'value': row['screening_score']}
                    for row in rankings
                ],
                'hvi_intensity': [
                    {'community': row['community'], 'value': row.get('hvi_intensity_score')}
                    for row in rankings
                ],
                'risk_burden': [
                    {'community': row['community'], 'value': row.get('risk_burden_score')}
                    for row in rankings
                ],
                'risk_index': [],
                'vulnerability': [],
                'uncertainty': [],
                'hotspot': [],
            },
            'equity_stratification': {
                'quartiles': [],
                'priority_communities': [],
            },
            'methodology': methodology,
            'management_suggestions': [],
        }

    def _attach_optional_screening_weather_context(self, result, weather_data):
        """静态筛查建成后再尝试附加 DLNM 天气上下文。"""
        if not isinstance(result, dict) or not isinstance(weather_data, dict):
            return result

        temperature = observed_temperature(weather_data)
        if temperature is None:
            return result

        # 已核验的气温不因超出模型支持范围而消失。缺失的模型值也不能替换为 1。
        try:
            macro_rr, lag_count = self._evaluate_macro_rr(weather_data, temperature)
            macro_rr = self._finite_number(macro_rr)
        except Exception:
            macro_rr, lag_count = None, 0
            if has_app_context():
                current_app.logger.warning('社区筛查保留气温参考，DLNM 暂不可用。')

        rr_available = macro_rr is not None and macro_rr > 0
        result['macro_weather'] = {
            'available': True,
            'temperature': temperature,
            'rr': round(macro_rr, 3) if rr_available else None,
            'rr_available': rr_available,
            'lag_temperatures_used': lag_count if rr_available else 0,
            'used_in_ranking': False,
            'role': 'context_only',
        }
        ranking_metadata = result.get('ranking_metadata')
        if isinstance(ranking_metadata, dict):
            ranking_metadata['weather_context_available'] = True
        return result

    def generate_community_risk_map(self, weather_data, target_date=None, window_days=30, disease_filter=''):
        """
        生成社区风险地图数据（学术增强版）。

        主要输出：
        1) 天气驱动风险（DLNM RR）
        2) 历史负担校准（SIR + 95%CI + 经验贝叶斯平滑）
        3) 不确定性（CI宽度 + RR>1概率）
        4) 空间热点显著性（Gi* 近似）
        5) 0-4等级风险与 Impact×Likelihood 矩阵
        """
        # 社区表可在服务创建后继续增改。每次计算前刷新小型档案表，
        # 避免新社区病历被旧内存清单误判为“未匹配”。
        if has_app_context():
            self._load_community_profiles()

        try:
            from core.time_utils import today_local
        except Exception:
            today_local = lambda: datetime.now().date()  # noqa: E731

        try:
            window_days = max(7, min(int(window_days or 30), 120))
        except (TypeError, ValueError):
            window_days = 30
        if target_date is None:
            target_date = today_local()

        has_complete_profile = any(
            self._profile_readiness(profile)['ready']
            for profile in self.community_profiles.values()
        )
        if not has_complete_profile:
            # 先完成与天气、DLNM、病历独立的静态筛查，
            # 随后才尝试附加可失败的天气上下文。
            exploratory_result = self._build_exploratory_geospatial_screening_result(
                temperature=None,
                macro_rr=None,
                lag_count=0,
                target_date=target_date,
                window_days=window_days,
                disease_filter=disease_filter,
            )
            if exploratory_result is not None:
                return self._attach_optional_screening_weather_context(
                    exploratory_result,
                    weather_data,
                )

        if not isinstance(weather_data, dict) or bool(weather_data.get('is_mock')):
            return {
                'data_available': False,
                'data_status': {
                    'available': False,
                    'code': 'weather_unavailable',
                    'source': 'weather_gate',
                    'message': '实时天气不可用或为模拟数据，正式社区风险计算已 fail-closed 停止。',
                },
                'map_data': {'type': 'FeatureCollection', 'features': []},
                'rankings': [],
                'summary': {
                    'data_available': False,
                    'data_status': 'weather_unavailable',
                    'data_message': '实时天气不可用，正式社区风险计算已停止。',
                    'total_communities': len(self.community_profiles),
                    'ranked_communities': 0,
                    'unranked_communities': len(self.community_profiles),
                    'high_risk_count': None,
                    'medium_risk_count': None,
                    'low_risk_count': None,
                    'total_expected_excess': None,
                    'historical_component_available': False,
                    'risk_weights': {},
                },
                'macro_weather': {'available': False, 'temperature': None, 'rr': None, 'lag_temperatures_used': 0},
                'impact_likelihood_matrix': {
                    'data_available': False,
                    'impact_levels': ['low', 'medium', 'high', 'very_high'],
                    'likelihood_levels': ['low', 'medium', 'high', 'very_high'],
                    'counts': {},
                },
                'layers': {'risk_index': [], 'vulnerability': [], 'uncertainty': [], 'hotspot': []},
                'equity_stratification': {'quartiles': [], 'priority_communities': []},
                'management_suggestions': [],
                'methodology': ['实时天气缺失或未通过核验，正式社区风险计算已 fail-closed 停止。'],
            }

        temperature = observed_temperature(weather_data)
        if temperature is None:
            return {
                'data_available': False,
                'data_status': {
                    'available': False,
                    'code': 'weather_unavailable',
                    'source': 'weather_gate',
                    'message': '缺少有效实测温度，正式社区风险计算已 fail-closed 停止。',
                },
                'map_data': {'type': 'FeatureCollection', 'features': []},
                'rankings': [],
                'summary': {
                    'data_available': False,
                    'data_status': 'weather_unavailable',
                    'data_message': '缺少有效实测温度，正式社区风险计算已停止。',
                    'total_communities': len(self.community_profiles),
                    'ranked_communities': 0,
                    'unranked_communities': len(self.community_profiles),
                    'high_risk_count': None,
                    'medium_risk_count': None,
                    'low_risk_count': None,
                    'total_expected_excess': None,
                    'historical_component_available': False,
                    'risk_weights': {},
                },
                'macro_weather': {'available': False, 'temperature': None, 'rr': None, 'lag_temperatures_used': 0},
                'impact_likelihood_matrix': {
                    'data_available': False,
                    'impact_levels': ['low', 'medium', 'high', 'very_high'],
                    'likelihood_levels': ['low', 'medium', 'high', 'very_high'],
                    'counts': {},
                },
                'layers': {'risk_index': [], 'vulnerability': [], 'uncertainty': [], 'hotspot': []},
                'equity_stratification': {'quartiles': [], 'priority_communities': []},
                'management_suggestions': [],
                'methodology': ['缺少有效实测温度，正式社区风险计算已 fail-closed 停止。'],
            }

        macro_rr, lag_count = None, 0
        if has_complete_profile:
            try:
                macro_rr, lag_count = self._evaluate_macro_rr(weather_data, temperature)
                macro_rr = self._finite_number(macro_rr)
            except Exception:
                # 相对风险模型不可用时只保留有独立输入依据的天气层。
                macro_rr, lag_count = None, 0
            if macro_rr is None or macro_rr <= 0:
                macro_rr, lag_count = None, 0

        # Layer 1 纯气象危险度（与社区人口/环境因子严格正交，绝不重复混入）
        low, high = daily_extremes(weather_data) if heat_ready(weather_data) else (None, None)
        air_ok = verified_air(weather_data)
        layer1_weather = compute_layer1_weather_hazard(
            temp_c=temperature,
            tmax_c=high,
            tmin_c=low,
            rh_pct=measurement(weather_data.get('humidity'), 0, 100),
            wind_ms=wind_speed_ms(weather_data),
            aqi=weather_data.get('aqi') if air_ok else None,
            pm25=weather_data.get('pm25') if air_ok else None,
            air_quality_available=air_ok,
        )
        if layer1_weather.get('status') == 'ok' and layer1_weather.get('H_t') is not None:
            orthogonal_h_t = float(layer1_weather['H_t'])
        elif macro_rr is not None:
            orthogonal_h_t = float(np.clip((macro_rr - 1.0) / 1.5, 0.0, 1.0))
        else:
            orthogonal_h_t = None

        # 2) 计算天气驱动风险底图（模式 A 解耦 VI 与天气危险度）
        community_risks = []
        for name, profile in self.community_profiles.items():
            risk = self.calculate_community_risk_score(
                name,
                macro_rr,
                target_date,
                decouple_vi_from_hazard=True,
                independent_hazard=orthogonal_h_t,
            )
            coordinate = self._configured_coordinate(name)
            risk['latitude'] = coordinate['latitude']
            risk['longitude'] = coordinate['longitude']
            risk['coordinate_available'] = coordinate['available']
            risk['coordinate_source'] = coordinate['source']
            risk['coordinate_status'] = coordinate['status']
            risk['coordinate_message'] = coordinate['message']
            risk['green_space_ratio'] = profile.get('green_space_ratio')
            risk['heat_island_index'] = profile.get('heat_island_index')
            risk['medical_accessibility'] = profile.get('medical_accessibility')
            community_risks.append(risk)

        if not community_risks:
            exploratory_result = self._build_exploratory_geospatial_screening_result(
                temperature=temperature,
                macro_rr=macro_rr,
                lag_count=lag_count,
                target_date=target_date,
                window_days=window_days,
                disease_filter=disease_filter,
            )
            if exploratory_result is not None:
                return exploratory_result

            profile_status = getattr(self, 'community_profile_status', {
                'available': False,
                'code': 'community_profiles_unavailable',
                'source': 'community_table',
                'message': '社区档案当前不可用，本次不生成社区风险排名。',
            })
            return {
                'data_available': False,
                'data_status': profile_status,
                'map_data': {'type': 'FeatureCollection', 'features': []},
                'rankings': [],
                'summary': {
                    'data_available': False,
                    'data_status': profile_status.get('code', 'community_profiles_unavailable'),
                    'data_message': profile_status.get('message'),
                    'community_profile_source': profile_status.get('source'),
                    'total_communities': 0,
                    'high_risk_count': None,
                    'medium_risk_count': None,
                    'low_risk_count': None,
                    'ranked_communities': 0,
                    'unranked_communities': 0,
                    'missing_coordinate_count': 0,
                    'total_expected_excess': None,
                    'historical_component_available': False,
                    'risk_weights': {},
                    'baseline_rate_per_person_day': None,
                    'median_uncertainty_index': None,
                },
                'macro_weather': {
                    'temperature': temperature,
                    'rr': round(macro_rr, 3) if macro_rr is not None else None,
                    'rr_available': macro_rr is not None,
                    'lag_temperatures_used': lag_count
                },
                'impact_likelihood_matrix': {
                    'data_available': False,
                    'impact_levels': ['low', 'medium', 'high', 'very_high'],
                    'likelihood_levels': ['low', 'medium', 'high', 'very_high'],
                    'counts': {}
                },
                'layers': {
                    'risk_index': [],
                    'vulnerability': [],
                    'uncertainty': [],
                    'hotspot': []
                },
                'management_suggestions': [],
                'methodology': [profile_status.get('message')]
            }

        eligible_risks = [
            item for item in community_risks if item.get('ranking_eligible') is True
        ]
        ineligible_risks = [
            item for item in community_risks if item.get('ranking_eligible') is not True
        ]

        # 完整画像无人通过时，公开 GIS 筛查使用独立字段、独立语义与独立输出。
        # 证据模块无法识别当前 Community 表时继续沿用下方失败关闭结果。
        if not eligible_risks:
            exploratory_result = self._build_exploratory_geospatial_screening_result(
                temperature=temperature,
                macro_rr=macro_rr,
                lag_count=lag_count,
                target_date=target_date,
                window_days=window_days,
                disease_filter=disease_filter,
            )
            if exploratory_result is not None:
                return exploratory_result

        # 3) 相对指数与分位只在字段完整的社区之间计算。
        risk_scores = np.array(
            [float(item['risk_score']) for item in eligible_risks if item['risk_score'] is not None],
            dtype=float,
        )
        mean_score = float(np.mean(risk_scores)) if risk_scores.size else 0.0
        raw_percentiles = self._percentile_map({
            item['community']: float(item['risk_score'])
            for item in eligible_risks if item['risk_score'] is not None
        })
        for item in eligible_risks:
            if item['risk_score'] is None:
                item['relative_index'] = item['percentile_rank'] = None
                continue
            score = float(item['risk_score'])
            item['relative_index'] = round((score / mean_score * 100.0), 1) if mean_score > 0 else 100.0
            item['percentile_rank'] = round(raw_percentiles.get(item['community'], 0.0), 1)

        # 4) 没有完整档案时不查病历。无法查询的窗口和实际统计为零的窗口严格区分。
        eligible_names = {item['community'] for item in eligible_risks}
        medical_summary = (
            self._collect_medical_counts(target_date, window_days, disease_filter=disease_filter)
            if eligible_names and self._include_residents else None
        )
        counts_by_community = {
            name: int(count)
            for name, count in (medical_summary or {}).get('counts_by_community', {}).items()
            if name in eligible_names
        }
        analysis_days = max(1, int(window_days))
        total_population = sum(float(item['population']) for item in eligible_risks)
        matched_records = sum(counts_by_community.values()) if medical_summary else None
        excluded_profile_records = (
            max(int(medical_summary['matched_records']) - matched_records, 0)
            if medical_summary else None
        )
        historical_component_available = (
            matched_records is not None and matched_records > 0 and total_population > 0
        )
        baseline_rate_per_person_day = None
        if historical_component_available:
            baseline_rate_per_person_day = matched_records / (total_population * analysis_days)

        expected_lookup = {}
        observed_lookup = {}
        expected_sum = 0.0
        observed_sum = 0
        for item in eligible_risks:
            community = item['community']
            observed = int(counts_by_community.get(community, 0)) if historical_component_available else None
            pop = float(item['population'])
            expected = (
                baseline_rate_per_person_day * pop * analysis_days
                if historical_component_available and pop > 0 else None
            )
            expected_lookup[community] = expected
            observed_lookup[community] = observed
            if expected is not None:
                expected_sum += expected
            if observed is not None:
                observed_sum += observed

        global_sir = (
            observed_sum / expected_sum
            if historical_component_available and expected_sum > 0 else None
        )
        for item in eligible_risks:
            community = item['community']
            observed = observed_lookup.get(community)
            expected = expected_lookup.get(community)

            if not historical_component_available:
                item['historical_component_available'] = False
                item['observed_cases'] = None
                item['expected_cases'] = None
                item['sir'] = None
                item['ci_low'] = None
                item['ci_high'] = None
                item['smoothed_sir'] = None
                item['probability_exceed_baseline'] = None
                item['certainty'] = 'unavailable'
                item['uncertainty_index'] = None
                continue

            rr, ci_low, ci_high = self._rr_with_ci(observed, expected)
            prob_above_one = self._probability_rr_above_one(rr, observed)

            # 经验贝叶斯平滑，减少小样本社区波动
            prior_strength = 8.0
            if rr is None:
                smoothed_sir = None
            else:
                shrink_w = (expected / (expected + prior_strength)) if expected else 0.0
                smoothed_sir = shrink_w * rr + (1.0 - shrink_w) * global_sir

            certainty = 'high'
            if expected is None or expected < 3:
                certainty = 'low'
            elif expected < 8:
                certainty = 'medium'

            ci_width = (ci_high - ci_low) if (ci_low is not None and ci_high is not None) else 3.0
            uncertainty_index = min(100.0, ci_width * 30.0 + (20.0 if certainty == 'low' else 8.0 if certainty == 'medium' else 0.0))

            item['historical_component_available'] = True
            item['observed_cases'] = observed
            item['expected_cases'] = round(expected, 3) if expected is not None else None
            item['sir'] = round(rr, 3) if rr is not None else None
            item['ci_low'] = round(ci_low, 3) if ci_low is not None else None
            item['ci_high'] = round(ci_high, 3) if ci_high is not None else None
            item['smoothed_sir'] = round(smoothed_sir, 3) if smoothed_sir is not None else None
            item['probability_exceed_baseline'] = round(float(np.clip(prob_above_one, 0.0, 1.0)), 4)
            item['certainty'] = certainty
            item['uncertainty_index'] = round(float(np.clip(uncertainty_index, 0.0, 100.0)), 1)

        # 5) SVI-like 多主题脆弱性（灵感来自 CDC SVI）
        sensitivity_raw = {}
        exposure_raw = {}
        adaptive_gap_raw = {}
        for item in eligible_risks:
            name = item['community']
            elderly = float(item['elderly_ratio'])
            chronic = float(item['chronic_disease_ratio'])
            heat_island = float(item['heat_island_index'])
            green_space = float(item['green_space_ratio'])
            medical_access = float(item['medical_accessibility'])
            sensitivity_raw[name] = 0.6 * elderly + 0.4 * chronic
            exposure_raw[name] = heat_island
            adaptive_gap_raw[name] = 0.5 * (1.0 - green_space) + 0.5 * (1.0 - medical_access)

        sensitivity_pct = self._percentile_map(sensitivity_raw)
        exposure_pct = self._percentile_map(exposure_raw)
        adaptive_gap_pct = self._percentile_map(adaptive_gap_raw)

        # 6) 风险综合：天气危险度 + 脆弱性 + 历史负担
        if historical_component_available:
            burden_values = {}
            for item in eligible_risks:
                burden_value = item.get('smoothed_sir')
                if burden_value is None:
                    burden_value = item.get('sir')
                if burden_value is not None:
                    burden_values[item['community']] = float(burden_value)
            burden_pct = self._percentile_map(burden_values)
        else:
            burden_pct = {}

        matrix_impact_levels = ['low', 'medium', 'high', 'very_high']
        matrix_likelihood_levels = ['low', 'medium', 'high', 'very_high']
        matrix_counts = {
            impact: {likelihood: 0 for likelihood in matrix_likelihood_levels}
            for impact in matrix_impact_levels
        }
        impact_rank = {name: idx + 1 for idx, name in enumerate(matrix_impact_levels)}
        likelihood_rank = {name: idx + 1 for idx, name in enumerate(matrix_likelihood_levels)}

        for item in eligible_risks:
            name = item['community']
            svi_percentile = (
                0.40 * sensitivity_pct.get(name, 0.0)
                + 0.25 * exposure_pct.get(name, 0.0)
                + 0.35 * adaptive_gap_pct.get(name, 0.0)
            )
            hazard_pct = float(item.get('normalized_score') or 0.0)
            if historical_component_available:
                burden = burden_pct.get(name, 50.0)
                risk_weights = {'weather': 0.45, 'svi': 0.35, 'burden': 0.20}
                uncertainty_penalty = (
                    0.93 if float(item.get('uncertainty_index') or 0.0) >= 70 else 1.0
                )
            else:
                # 历史分量缺失时，把可用权重 0.45/0.35 重新归一化到总和 1。
                burden = None
                risk_weights = {'weather': 0.5625, 'svi': 0.4375, 'burden': 0.0}
                uncertainty_penalty = 1.0

            weather_contribution = risk_weights['weather'] * hazard_pct
            svi_contribution = risk_weights['svi'] * svi_percentile
            burden_contribution = risk_weights['burden'] * (burden or 0.0)
            pre_penalty_total = weather_contribution + svi_contribution + burden_contribution
            risk_index = pre_penalty_total * uncertainty_penalty
            risk_index = float(np.clip(risk_index, 0.0, 100.0))

            # 正交非补偿 Layer 5 评估（core.normalization）：
            # 物理气象 H_t 仅含气象；环境暴露 E_env 仅含热岛与低绿地；结构脆弱 S_vuln 仅含老龄、慢病、可达性缺口及历史 O/E。
            heat_island_norm = external_goalpost_normalize(item['heat_island_index'], 0.0, 1.0) or 0.0
            low_green_norm = external_goalpost_normalize(1.0 - float(item['green_space_ratio']), 0.0, 1.0) or 0.0
            e_env = float(np.clip(0.60 * heat_island_norm + 0.40 * low_green_norm, 0.0, 1.0))

            elderly_norm = external_goalpost_normalize(item['elderly_ratio'], 0.0, 1.0) or 0.0
            chronic_norm = external_goalpost_normalize(item['chronic_disease_ratio'], 0.0, 1.0) or 0.0
            access_gap_norm = external_goalpost_normalize(1.0 - float(item['medical_accessibility']), 0.0, 1.0) or 0.0
            s_struct = float(np.clip(0.40 * elderly_norm + 0.35 * chronic_norm + 0.25 * access_gap_norm, 0.0, 1.0))

            smoothed_oe = item.get('smoothed_sir')
            if historical_component_available and self._finite_number(smoothed_oe) is not None:
                p_surge = external_goalpost_normalize(float(smoothed_oe), 0.5, 2.5) or 0.0
                s_vuln = float(np.clip(0.75 * s_struct + 0.25 * p_surge, 0.0, 1.0))
            else:
                s_vuln = s_struct

            sys_prep = compute_layer5_sys_prep(
                h_t=orthogonal_h_t,
                e_pop_tilde=e_env,
                s_sys=s_vuln,
            )
            orthogonal_score = float(sys_prep['sys_prep_score']) if sys_prep.get('status') == 'ok' else risk_index

            heatrisk_level, heatrisk_label, heatrisk_color = self._heatrisk_level_from_index(risk_index)

            # 彻底移除旧版 risk_index*0.75 + 6*Excess 的多重计权，改为正交非补偿 Layer 5 行动优先级分。
            impact_score = float(np.clip(orthogonal_score, 0.0, 100.0))
            impact_bucket = self._to_four_level_bucket(impact_score)
            if historical_component_available:
                likelihood_score = float(item['probability_exceed_baseline']) * 100.0
                if item.get('certainty') == 'high':
                    likelihood_score += 10.0
                elif item.get('certainty') == 'low':
                    likelihood_score -= 10.0
                likelihood_score = float(np.clip(likelihood_score, 0.0, 100.0))
                likelihood_bucket = self._to_four_level_bucket(likelihood_score)
                matrix_counts[impact_bucket][likelihood_bucket] += 1
                matrix_score = impact_rank[impact_bucket] * likelihood_rank[likelihood_bucket]
            else:
                likelihood_bucket = None
                matrix_score = None

            item['svi_percentile'] = round(svi_percentile, 1)
            item['theme_scores'] = {
                'sensitivity': round(sensitivity_pct.get(name, 0.0), 1),
                'exposure': round(exposure_pct.get(name, 0.0), 1),
                'adaptive_gap': round(adaptive_gap_pct.get(name, 0.0), 1)
            }
            item['historical_component_available'] = historical_component_available
            item['burden_percentile'] = round(float(burden), 1) if burden is not None else None
            item['weather_hazard_score'] = round(hazard_pct, 1)
            item['uncertainty_penalty'] = uncertainty_penalty
            item['risk_weights'] = risk_weights
            item['risk_contributions'] = {
                'weather': round(weather_contribution, 2),
                'svi': round(svi_contribution, 2),
                'burden': round(burden_contribution, 2),
                'before_penalty': round(pre_penalty_total, 2),
                'after_penalty': round(risk_index, 2),
            }
            item['risk_index'] = round(risk_index, 1)
            item['orthogonal_risk_index'] = round(orthogonal_score, 2)
            item['sys_prep_score'] = round(orthogonal_score, 2)
            item['orthogonal_weather_hazard'] = round(orthogonal_h_t * 100.0, 2)
            item['orthogonal_exposure_score'] = round(e_env * 100.0, 2)
            item['orthogonal_vulnerability_score'] = round(s_vuln * 100.0, 2)
            item['orthogonal_components'] = {
                'H_t': round(orthogonal_h_t, 4),
                'E_env': round(e_env, 4),
                'S_vuln': round(s_vuln, 4),
                'method': 'core.normalization.compute_layer5_sys_prep',
                'double_counting_eliminated': True,
                'legacy_6x_excess_removed': True,
            }
            item['score_role'] = 'exploratory_community_action_priority'
            item['claim_ceiling'] = '仅作群体级社区行动排序参考，全县门诊拟合校准不代表逐村或逐户就诊准确率。'
            item['heatrisk_level'] = heatrisk_level
            item['heatrisk_label'] = heatrisk_label
            item['heatrisk_color'] = heatrisk_color
            item['impact_bucket'] = impact_bucket
            item['likelihood_bucket'] = likelihood_bucket
            item['matrix_score'] = matrix_score

        # 缺失关键字段的社区保留在 API 中便于补数据，
        # 所有风险、排名、就诊增量和行动字段都保持空值。
        for item in ineligible_risks:
            item.update({
                'relative_index': None,
                'percentile_rank': None,
                'historical_component_available': False,
                'observed_cases': None,
                'expected_cases': None,
                'sir': None,
                'ci_low': None,
                'ci_high': None,
                'smoothed_sir': None,
                'probability_exceed_baseline': None,
                'certainty': 'unavailable',
                'uncertainty_index': None,
                'svi_percentile': None,
                'theme_scores': {},
                'burden_percentile': None,
                'weather_hazard_score': None,
                'uncertainty_penalty': None,
                'risk_weights': {},
                'risk_contributions': {},
                'risk_index': None,
                'orthogonal_risk_index': None,
                'sys_prep_score': None,
                'orthogonal_weather_hazard': None,
                'orthogonal_exposure_score': None,
                'orthogonal_vulnerability_score': None,
                'orthogonal_components': {},
                'score_role': None,
                'claim_ceiling': None,
                'heatrisk_level': None,
                'heatrisk_label': '数据不足',
                'heatrisk_color': '#94a3b8',
                'impact_bucket': None,
                'likelihood_bucket': None,
                'matrix_score': None,
                'equity_stratum': None,
            })

        # 7) 空间热点显著性（Gi*）
        self._compute_hotspot_stats(community_risks)

        # 只对通过数据门的社区排序；其余社区放在列表末尾并标记未排名。
        ranked_rows = sorted(
            eligible_risks,
            key=lambda row: float(row['risk_index']),
            reverse=True
        )
        for idx, row in enumerate(ranked_rows, start=1):
            row['rank'] = idx
        unranked_rows = sorted(ineligible_risks, key=lambda row: row['community'])
        for row in unranked_rows:
            row['rank'] = None
        rankings = ranked_rows + unranked_rows

        # GeoJSON
        geojson_features = []
        for row in ranked_rows:
            if row.get('coordinate_available') is not True:
                continue
            feature = {
                'type': 'Feature',
                'geometry': {
                    'type': 'Point',
                    'coordinates': [row['longitude'], row['latitude']]
                },
                'properties': {
                    'name': row['community'],
                    'risk_score': row['normalized_score'],
                    'risk_level': row['risk_level'],
                    'color': row['color'],
                    'population': row['population'],
                    'elderly_ratio': row['elderly_ratio'],
                    'vi': row['components']['vulnerability_index'],
                    'relative_index': row.get('relative_index', 100.0),
                    'percentile_rank': row.get('percentile_rank', 0.0),
                    'risk_index': row.get('risk_index', row.get('normalized_score', 0.0)),
                    'orthogonal_risk_index': row.get('orthogonal_risk_index'),
                    'sys_prep_score': row.get('sys_prep_score'),
                    'weather_hazard_score': row.get('weather_hazard_score', row.get('normalized_score', 0.0)),
                    'historical_component_available': row.get('historical_component_available', False),
                    'burden_percentile': row.get('burden_percentile'),
                    'uncertainty_penalty': row.get('uncertainty_penalty', 1.0),
                    'risk_weights': row.get('risk_weights', {}),
                    'risk_contributions': row.get('risk_contributions', {}),
                    'orthogonal_components': row.get('orthogonal_components', {}),
                    'hazard_formula': row.get('hazard_formula', {}),
                    'heatrisk_level': row.get('heatrisk_level', 0),
                    'uncertainty_index': row.get('uncertainty_index'),
                    'hotspot_category': row.get('hotspot_category', '数据不足')
                }
            }
            geojson_features.append(feature)

        map_data = {
            'type': 'FeatureCollection',
            'features': geojson_features,
            'unmapped_communities': [
                row['community']
                for row in rankings
                if row.get('coordinate_available') is not True
            ],
        }

        management_suggestions = (
            self._generate_management_suggestions(ranked_rows, weather_data)
            if target_date == today_local() else []
        )

        heatrisk_counts = {str(level): 0 for level in range(5)}
        hotspot_counts = {
            '热点(99%)': 0,
            '热点(95%)': 0,
            '冷点(99%)': 0,
            '冷点(95%)': 0,
            '无显著': 0,
            '样本不足': 0,
            '无坐标': 0,
        }
        uncertainty_values = []
        for row in ranked_rows:
            level_key = str(int(row['heatrisk_level']))
            heatrisk_counts[level_key] = heatrisk_counts.get(level_key, 0) + 1
            hotspot_label = row.get('hotspot_category', '无显著')
            hotspot_counts[hotspot_label] = hotspot_counts.get(hotspot_label, 0) + 1
            if row.get('uncertainty_index') is not None:
                uncertainty_values.append(float(row['uncertainty_index']))
        median_uncertainty = float(np.median(uncertainty_values)) if uncertainty_values else None

        data_coverage_ratio = (
            matched_records / medical_summary['total_records']
            if medical_summary and medical_summary['total_records'] > 0 else None
        )

        layers = {
            'risk_index': [
                {'community': row['community'], 'value': row['risk_index']}
                for row in ranked_rows
            ],
            'vulnerability': [
                {'community': row['community'], 'value': row['svi_percentile']}
                for row in ranked_rows
            ],
            'uncertainty': [
                {'community': row['community'], 'value': row.get('uncertainty_index')}
                for row in ranked_rows
            ],
            'hotspot': [
                {'community': row['community'], 'category': row.get('hotspot_category', '数据不足')}
                for row in ranked_rows
            ]
        }

        # 8) 公平性分层（按 SVI-like 分位分层）
        strata_map = {'Q1': [], 'Q2': [], 'Q3': [], 'Q4': []}
        for row in ranked_rows:
            svi = float(row.get('svi_percentile') or 0.0)
            if svi >= 75:
                stratum = 'Q4'
            elif svi >= 50:
                stratum = 'Q3'
            elif svi >= 25:
                stratum = 'Q2'
            else:
                stratum = 'Q1'
            row['equity_stratum'] = stratum
            strata_map[stratum].append(row)

        quartile_defs = [
            ('Q4', '最高脆弱'),
            ('Q3', '较高脆弱'),
            ('Q2', '中等脆弱'),
            ('Q1', '较低脆弱')
        ] if ranked_rows else []
        quartile_rows = []
        for key, label in quartile_defs:
            rows = strata_map.get(key, [])
            if rows:
                avg_risk_index = float(np.mean([float(r.get('risk_index') or 0.0) for r in rows]))
                uncertainty_items = [
                    float(r['uncertainty_index'])
                    for r in rows if r.get('uncertainty_index') is not None
                ]
                avg_uncertainty = (
                    float(np.mean(uncertainty_items)) if uncertainty_items else None
                )
                high_heatrisk = sum(1 for r in rows if int(r.get('heatrisk_level') or 0) >= 3)
            else:
                avg_risk_index = 0.0
                avg_uncertainty = None
                high_heatrisk = 0
            quartile_rows.append({
                'stratum': key,
                'label': label,
                'count': len(rows),
                'avg_risk_index': round(avg_risk_index, 1),
                'avg_uncertainty': round(avg_uncertainty, 1) if avg_uncertainty is not None else None,
                'high_heatrisk_count': high_heatrisk
            })

        priority_candidates = [
            row for row in ranked_rows
            if float(row.get('svi_percentile') or 0.0) >= 75.0
            and (
                float(row.get('risk_index') or 0.0) >= 60.0
                or int(row.get('heatrisk_level') or 0) >= 3
            )
        ]
        if not priority_candidates:
            priority_candidates = sorted(
                ranked_rows,
                key=lambda row: (
                    float(row.get('svi_percentile') or 0.0) * 0.55
                    + float(row.get('risk_index') or 0.0) * 0.45
                ),
                reverse=True
            )[:5]

        priority_rows = []
        for row in priority_candidates[:8]:
            if int(row.get('heatrisk_level') or 0) >= 3:
                action = '优先安排巡访与高风险人群随访，必要时增加临时接诊能力。'
            elif float(row.get('uncertainty_index') or 0.0) >= 70:
                action = '优先补全数据与病例核验，避免高脆弱社区因样本不足低估风险。'
            else:
                action = '优先开展健康宣教与分层干预，提前准备防暑/防寒资源。'
            priority_rows.append({
                'community': row.get('community'),
                'equity_stratum': row.get('equity_stratum', 'Q4'),
                'svi_percentile': round(float(row.get('svi_percentile') or 0.0), 1),
                'risk_index': round(float(row.get('risk_index') or 0.0), 1),
                'heatrisk_level': int(row.get('heatrisk_level') or 0),
                'uncertainty_index': round(float(row.get('uncertainty_index') or 0.0), 1),
                'recommended_action': action
            })
        equity_priority_count = len(priority_rows)

        if ranked_rows and unranked_rows:
            data_status_code = 'partial_vulnerability_data'
            data_message = (
                f'{len(ranked_rows)} 个社区已参与排名；'
                f'{len(unranked_rows)} 个社区数据不足，未参与排名。'
            )
        elif ranked_rows:
            data_status_code = 'available'
            data_message = f'{len(ranked_rows)} 个社区字段完整，已参与排名。'
        else:
            data_status_code = 'insufficient_vulnerability_data'
            data_message = (
                f'{len(unranked_rows)} 个社区均缺少关键脆弱性或实测基线字段，'
                '数据不足，未参与排名。'
            )

        missing_coordinate_count = sum(
            1 for row in rankings if row.get('coordinate_available') is not True
        )

        return {
            'data_available': bool(ranked_rows),
            'data_status': {
                'available': bool(ranked_rows),
                'code': data_status_code,
                'source': 'community_table',
                'message': data_message,
            },
            'map_data': map_data,
            'rankings': [
                {
                    'rank': row['rank'],
                    'community': row['community'],
                    'ranking_eligible': row.get('ranking_eligible') is True,
                    'data_status': row.get('data_status'),
                    'data_message': row.get('data_message'),
                    'missing_fields': row.get('missing_fields', []),
                    'invalid_fields': row.get('invalid_fields', []),
                    'uses_proxy_values': row.get('uses_proxy_values', False),
                    'latitude': row.get('latitude'),
                    'longitude': row.get('longitude'),
                    'coordinate_available': row.get('coordinate_available') is True,
                    'coordinate_source': row.get('coordinate_source'),
                    'coordinate_status': row.get('coordinate_status'),
                    'coordinate_message': row.get('coordinate_message'),
                    'risk_score': row.get('normalized_score'),
                    'risk_level': row['risk_level'],
                    'population': row['population'],
                    'elderly_ratio': row.get('elderly_ratio'),
                    'chronic_disease_ratio': row.get('chronic_disease_ratio'),
                    'vulnerability_index': row['components'].get('vulnerability_index'),
                    'expected_excess_visits': row.get('expected_excess_visits'),
                    'relative_index': row.get('relative_index'),
                    'percentile_rank': row.get('percentile_rank'),
                    'risk_index': row.get('risk_index'),
                    'orthogonal_risk_index': row.get('orthogonal_risk_index'),
                    'sys_prep_score': row.get('sys_prep_score'),
                    'orthogonal_weather_hazard': row.get('orthogonal_weather_hazard'),
                    'orthogonal_exposure_score': row.get('orthogonal_exposure_score'),
                    'orthogonal_vulnerability_score': row.get('orthogonal_vulnerability_score'),
                    'orthogonal_components': row.get('orthogonal_components', {}),
                    'score_role': row.get('score_role'),
                    'claim_ceiling': row.get('claim_ceiling'),
                    'weather_hazard_score': row.get('weather_hazard_score'),
                    'historical_component_available': row.get('historical_component_available', False),
                    'burden_percentile': row.get('burden_percentile'),
                    'uncertainty_penalty': row.get('uncertainty_penalty'),
                    'risk_weights': row.get('risk_weights', {}),
                    'risk_contributions': row.get('risk_contributions', {}),
                    'hazard_formula': row.get('hazard_formula'),
                    'heatrisk_level': row.get('heatrisk_level'),
                    'heatrisk_label': row.get('heatrisk_label', '数据不足'),
                    'heatrisk_color': row.get('heatrisk_color', '#94a3b8'),
                    'svi_percentile': row.get('svi_percentile'),
                    'theme_scores': row.get('theme_scores', {}),
                    'observed_cases': row.get('observed_cases'),
                    'expected_cases': row.get('expected_cases'),
                    'sir': row.get('sir'),
                    'ci_low': row.get('ci_low'),
                    'ci_high': row.get('ci_high'),
                    'smoothed_sir': row.get('smoothed_sir'),
                    'probability_exceed_baseline': row.get('probability_exceed_baseline'),
                    'certainty': row.get('certainty', 'unavailable'),
                    'uncertainty_index': row.get('uncertainty_index'),
                    'hotspot_category': row.get('hotspot_category', '数据不足'),
                    'hotspot_z': row.get('hotspot_z'),
                    'hotspot_p': row.get('hotspot_p'),
                    'impact_bucket': row.get('impact_bucket'),
                    'likelihood_bucket': row.get('likelihood_bucket'),
                    'matrix_score': row.get('matrix_score'),
                    'equity_stratum': row.get('equity_stratum')
                }
                for row in rankings
            ],
            'summary': {
                'data_available': bool(ranked_rows),
                'data_status': data_status_code,
                'data_message': data_message,
                'total_communities': len(rankings),
                'ranked_communities': len(ranked_rows),
                'unranked_communities': len(unranked_rows),
                'missing_coordinate_count': missing_coordinate_count,
                'ranked_missing_coordinate_count': sum(
                    1 for row in ranked_rows if row.get('coordinate_available') is not True
                ),
                'high_risk_count': sum(1 for row in ranked_rows if row['risk_level'] == '高风险') if ranked_rows else None,
                'medium_risk_count': sum(1 for row in ranked_rows if row['risk_level'] == '中风险') if ranked_rows else None,
                'low_risk_count': sum(1 for row in ranked_rows if row['risk_level'] == '低风险') if ranked_rows else None,
                'total_expected_excess': (
                    sum(row['expected_excess_visits'] for row in ranked_rows)
                    if ranked_rows and macro_rr is not None else None
                ),
                'analysis_date': str(target_date),
                'window_days': analysis_days,
                'disease_filter': disease_filter or '',
                'matched_records': matched_records,
                'historical_window_queried': medical_summary is not None,
                'total_records': medical_summary['total_records'] if medical_summary else None,
                'unmatched_records': medical_summary['unmatched_records'] if medical_summary else None,
                'excluded_incomplete_profile_records': excluded_profile_records,
                'historical_component_available': historical_component_available,
                'risk_weights': ranked_rows[0].get('risk_weights', {}) if ranked_rows else {},
                'data_coverage_ratio': round(data_coverage_ratio, 4) if data_coverage_ratio is not None else None,
                'baseline_rate_per_person_day': round(baseline_rate_per_person_day, 8) if baseline_rate_per_person_day is not None else None,
                'median_uncertainty_index': round(median_uncertainty, 1) if median_uncertainty is not None else None,
                'heatrisk_counts': heatrisk_counts if ranked_rows else {},
                'hotspot_counts': hotspot_counts if ranked_rows else {},
                'equity_priority_count': equity_priority_count if ranked_rows else None
            },
            'macro_weather': {
                'temperature': temperature,
                'rr': round(macro_rr, 3) if macro_rr is not None else None,
                'rr_available': macro_rr is not None,
                'lag_temperatures_used': lag_count
            },
            'impact_likelihood_matrix': {
                'data_available': bool(ranked_rows),
                'impact_levels': matrix_impact_levels,
                'likelihood_levels': matrix_likelihood_levels,
                'counts': matrix_counts
            },
            'layers': layers,
            'equity_stratification': {
                'quartiles': quartile_rows,
                'priority_communities': priority_rows
            },
            'methodology': [
                data_message,
                (
                    '完整性门：人口、老龄率、慢病率、绿地率、热岛指数、'
                    '医疗可达性与实测基线门诊量任一缺失，该社区即不计算、不排名、'
                    '不生成预计就诊或行动优先级。'
                ),
                (
                    '相对风险曲线不适用，按独立气象危险度 H_t × 100 比较行动准备，门诊增量和相对门诊指数留空。'
                    if ranked_rows and macro_rr is None else
                    '天气危险度上游公式（已剥离 VI 防重复计权）：Excess=max(Weather RR-1, 0)×1.0×BaselineVisits；'
                    'Hazard=clip((1-exp(-Excess/Efold))×100, 0, 100)。'
                    '并同步通过 core.normalization.compute_layer5_sys_prep 计算正交非补偿行动优先级分（orthogonal_risk_index）。'
                    if ranked_rows else
                    '本次无社区通过完整性门，未执行风险与预计就诊计算。'
                ),
                (
                    '社区风险=天气危险度(45%)+SVI-like脆弱性(35%)+历史负担(20%)，'
                    '并对高不确定性样本执行惩罚。'
                    if historical_component_available else
                    (
                        '本次没有可匹配的历史病例分量；已过门社区使用天气危险度'
                        '(56.25%)+SVI-like脆弱性(43.75%)，不使用历史不确定性惩罚。'
                        if ranked_rows else
                        '由于无社区通过完整性门，本次不生成综合风险权重结果。'
                    )
                ),
                (
                    '历史负担采用门诊记录 O/E + 95%CI，并使用经验贝叶斯平滑抑制小样本波动。'
                    if historical_component_available else
                    '门诊记录 O/E、95%CI、平滑 O/E、P(O/E>1)、历史负担与不确定性保持为空，等待可匹配病例数据。'
                ),
                '有历史分量时同时展示 CI 宽度与 P(O/E>1) 概率，避免仅给单点值。',
                (
                    '空间热点采用 Getis-Ord Gi* 思路给出显著性分级（95%/99%）。'
                    if historical_component_available else
                    '历史病例分量缺失时不计算空间热点显著性，相关字段显示数据不足。'
                ),
                (
                    '行动优先级使用正交非补偿 Impact（已移除 6×Excess 重复叠加）×Likelihood 四级矩阵（1-16分）支持人工分流、核查与行动排序；'
                    '全县门诊拟合参数不代表逐村或逐户就诊准确率。'
                    if historical_component_available else
                    (
                        '历史概率缺失时不生成 Impact×Likelihood 分值；全县门诊拟合参数不代表逐村或逐户就诊准确率。'
                        if ranked_rows else
                        '数据完整性不足，本次不生成行动优先级。'
                    )
                ),
                '公平性分层按脆弱性分位(Q1-Q4)聚合，仅包含通过完整性门的社区。',
                (
                    '地图与空间热点只使用 config.COMMUNITY_COORDS_GCJ 同名有效坐标；'
                    '缺失时标记无坐标，不使用数据库坐标兜底。'
                ),
            ],
            'action_observed_at': weather_data.get('observed_at') if management_suggestions else None,
            'management_suggestions': management_suggestions
        }
    
    def _generate_management_suggestions(self, ranked_rows, weather_data):
        """仅对今日、档案完整且综合等级达到高档的社区给出核对事项。名次本身不能触发建议。"""
        if not ranked_rows or not has_app_context() or not self._include_residents:
            return []
        from core.heat_inputs import heat_notice, outdoor_notices
        from core.time_utils import utcnow
        from core.weather import is_qweather_production_ready
        from services.reference_weather import validated_reference_weather

        now = utcnow()
        verified = validated_reference_weather(weather_data, now)
        if not is_qweather_production_ready(verified):
            return []
        targets = []
        for row in ranked_rows:
            name = row.get('community')
            score = measurement(row.get('risk_index'), 0, 100)
            if (row.get('ranking_eligible') is not True or score is None or score < 60
                    or row.get('heatrisk_level') not in (3, 4)
                    or name not in self.community_profiles
                    or not self._profile_readiness(self.community_profiles[name])['ready']):
                continue
            targets.append(name)
        if not targets:
            return []
        # 只引用站内同一套已核验天气信号，不推断独居者、额外门诊人次或医疗资源需求。
        suggestions = []
        outdoor = outdoor_notices(verified, now)
        for category, notice in (
            ('高温出行核对', heat_notice(verified, now)),
            ('低温出行核对', outdoor.get('cold')),
            ('大风出行核对', outdoor.get('wind')),
        ):
            if notice:
                suggestions.append({
                    'category': category, 'priority': 'high', 'advice': notice,
                    'target_communities': targets,
                })
        return suggestions

    def update_community_sensitivity(self, community_name, heat_sensitivity=None, cold_sensitivity=None):
        """
        更新社区天气敏感性参数 (v_c)
        
        这是模型中的关键参数，表示社区对高温/寒冷的额外敏感性
        """
        if community_name not in self.community_sensitivity:
            self.community_sensitivity[community_name] = {
                'heat_sensitivity': 1.0,
                'cold_sensitivity': 1.0
            }
        
        if heat_sensitivity is not None:
            self.community_sensitivity[community_name]['heat_sensitivity'] = heat_sensitivity
        
        if cold_sensitivity is not None:
            self.community_sensitivity[community_name]['cold_sensitivity'] = cold_sensitivity
    
    def public_coordinates(self):
        """只允许来自配置的有效同名公共点，不外发未核验的旧表坐标。"""
        from services.weather_alerts import safe_public_text
        coordinates = {}
        names = current_app.config.get('COMMUNITY_COORDS_GCJ') if has_app_context() else None
        for name in names if isinstance(names, dict) else ():
            if not safe_public_text(name) or name != name.strip():
                continue
            point = self._configured_coordinate(name)
            if point['available']:
                coordinates[name] = [point['longitude'], point['latitude']]
        return coordinates

    def map_directory(self, *, include_residents=False, detail=False):
        """页面和旧接口共用。只有核心人口、居民指标和静态信息能各自通过核验时才显示。

        旧表中的等级与脆弱性指数缺少方法、有效期和输入版本，不随居民汇总恢复。
        完整的空间与天气比较由独立的地图计算入口提供。
        """
        if has_app_context():
            self._load_community_profiles()
        rows = []
        for name, profile in self.community_profiles.items():
            point = self._configured_coordinate(name)
            item = {
                'name': name,
                'latitude': point['latitude'],
                'longitude': point['longitude'],
                'risk_level': None,
            }
            if include_residents:
                verified = profile.get('population_verified') is True
                indicators = verified and profile.get('resident_indicators_verified') is True
                item.update(
                    population=profile.get('population') if verified else None,
                    population_verified=verified,
                    population_as_of=profile.get('population_as_of') if verified else None,
                    vulnerability_index=None,
                )
                if detail:
                    item.update(
                        id=profile.get('id'),
                        elderly_ratio=profile.get('elderly_ratio') if indicators else None,
                        chronic_disease_ratio=profile.get('chronic_disease_ratio') if indicators else None,
                        resident_indicators_verified=indicators,
                    )
            rows.append(item)
        return rows

    def get_community_profile(self, community_name):
        """获取社区档案，复查上次读取后可能改变或撤回的来源。"""
        if has_app_context():
            self._load_community_profiles()
        if community_name in self.community_profiles:
            profile = self.community_profiles[community_name]
            vi_result = self.calculate_vulnerability_index(profile)
            return {**profile, 'vulnerability_details': vi_result}
        return None
    
    def get_all_communities(self):
        """获取所有社区列表，重新检查登记来源。"""
        if has_app_context():
            self._load_community_profiles()
        communities = []
        for name, profile in self.community_profiles.items():
            vi_result = self.calculate_vulnerability_index(profile)
            display = profile
            communities.append({
                'name': name,
                'population': display.get('population'),
                'elderly_ratio': display.get('elderly_ratio'),
                'chronic_disease_ratio': display.get('chronic_disease_ratio'),
                'population_verified': display.get('population_verified') is True,
                'population_notice': display.get('population_notice'),
                'population_as_of': display.get('population_as_of'),
                'vulnerability_index': vi_result['vulnerability_index'],
                'vulnerability_level': vi_result['level'],
                'ranking_eligible': vi_result.get('ranking_eligible', False),
                'data_status': vi_result.get('data_status'),
                'data_message': vi_result.get('data_message'),
            })

        # 完整社区按 VI 排序，数据不足社区只按名称置于末尾。
        return sorted(
            communities,
            key=lambda item: (
                item.get('ranking_eligible') is not True,
                -(float(item['vulnerability_index']) if item['vulnerability_index'] is not None else 0.0),
                item['name'],
            ),
        )


def get_community_service(*, include_residents=True):
    """请求间不共享可变档案，避免并发读到另一请求正在替换的资料。"""
    return CommunityRiskService(include_residents=include_residents)

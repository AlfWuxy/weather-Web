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
from functools import lru_cache
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
import json
import os
from flask import current_app, g, has_app_context
from core.constants import COMMUNITY_COORDS_GCJ
from services.community_history import calculate_community_history, percentile_ranks
from services.community_risk_inputs import DEFAULT_WINDOW_DAYS, clamp_window_days
from services.heat_risk_grid import (
    CELLS_GEOJSON_FILENAME,
    WORKBENCH_FILENAME,
    gcj02_to_wgs84,
    load_workbench,
    locate_cell,
    static_asset_path,
)
from utils.parsers import parse_finite_number

NEUTRAL_SPATIAL_DEFAULTS = {
    'green_space_ratio': 0.10,
    'heat_island_index': 0.50,
    'medical_accessibility': 0.60,
    'spatial_source': 'neutral_default',
    'gis_cell_id': None,
}


@lru_cache(maxsize=4)
def _load_gis_cell_metrics_cached(cells_mtime, wb_mtime):
    del cells_mtime, wb_mtime
    metrics_by_id = {}
    lst_values = []
    cells_path = static_asset_path(CELLS_GEOJSON_FILENAME)
    collection = json.loads(cells_path.read_text(encoding='utf-8'))
    for feature in collection.get('features', []):
        props = feature.get('properties') or {}
        if props.get('feature_type') != 'modis_cell':
            continue
        cell_id = props.get('cell_id')
        if not cell_id:
            continue
        lst_mean = parse_finite_number(props.get('q3_lst_c_mean'))
        if lst_mean is not None:
            lst_values.append(lst_mean)
        metrics_by_id[cell_id] = {
            'tree_cover_pct': parse_finite_number(props.get('tree_cover_pct')),
            'built_up_pct': parse_finite_number(props.get('built_up_pct')),
            'q3_lst_c_mean': lst_mean,
            'hazard_pct': None,
            'facility_km': None,
        }

    workbench = load_workbench()
    wb_cells = workbench.get('cells') or {}
    if isinstance(wb_cells, dict):
        cell_ids = wb_cells.get('cell_id') or []
        hazard_pcts = wb_cells.get('hazard_pct') or []
        facility_kms = wb_cells.get('facility_km') or []
        for idx, cell_id in enumerate(cell_ids):
            entry = metrics_by_id.get(cell_id)
            if entry is None:
                continue
            if idx < len(hazard_pcts):
                entry['hazard_pct'] = parse_finite_number(hazard_pcts[idx])
            if idx < len(facility_kms):
                entry['facility_km'] = parse_finite_number(facility_kms[idx])

    lst_min = min(lst_values) if lst_values else None
    lst_max = max(lst_values) if lst_values else None
    return metrics_by_id, lst_min, lst_max


def _gis_cell_metrics():
    try:
        cells_mtime = static_asset_path(CELLS_GEOJSON_FILENAME).stat().st_mtime
        wb_mtime = static_asset_path(WORKBENCH_FILENAME).stat().st_mtime
        return _load_gis_cell_metrics_cached(cells_mtime, wb_mtime)
    except (OSError, ValueError, KeyError, TypeError):
        return {}, None, None


def _lookup_gis_spatial_attributes(longitude, latitude, *, is_gcj02=False):
    lon = parse_finite_number(longitude)
    lat = parse_finite_number(latitude)
    if lon is None or lat is None:
        return dict(NEUTRAL_SPATIAL_DEFAULTS)

    metrics_by_id, lst_min, lst_max = _gis_cell_metrics()
    if not metrics_by_id:
        return dict(NEUTRAL_SPATIAL_DEFAULTS)

    cell_id = None
    try:
        if is_gcj02:
            w_lon, w_lat = gcj02_to_wgs84(lon, lat)
            cell_id = locate_cell(w_lon, w_lat)
            if cell_id is None:
                cell_id = locate_cell(lon, lat)
        else:
            cell_id = locate_cell(lon, lat)
            if cell_id is None:
                w_lon, w_lat = gcj02_to_wgs84(lon, lat)
                cell_id = locate_cell(w_lon, w_lat)
    except (OSError, ValueError, KeyError, TypeError):
        return dict(NEUTRAL_SPATIAL_DEFAULTS)

    entry = metrics_by_id.get(cell_id) if cell_id else None
    if entry is None:
        return dict(NEUTRAL_SPATIAL_DEFAULTS)

    tree_pct = entry.get('tree_cover_pct')
    green_space = (
        round(float(np.clip(tree_pct / 100.0, 0.0, 1.0)), 4)
        if tree_pct is not None else NEUTRAL_SPATIAL_DEFAULTS['green_space_ratio']
    )

    hazard_pct = entry.get('hazard_pct')
    lst_mean = entry.get('q3_lst_c_mean')
    built_pct = entry.get('built_up_pct')
    if hazard_pct is not None:
        heat_island = round(float(np.clip(hazard_pct / 100.0, 0.0, 1.0)), 4)
    elif lst_mean is not None and lst_min is not None and lst_max is not None and lst_max > lst_min:
        heat_island = round(float(np.clip((lst_mean - lst_min) / (lst_max - lst_min), 0.0, 1.0)), 4)
    elif built_pct is not None:
        heat_island = round(float(np.clip(built_pct / 100.0, 0.0, 1.0)), 4)
    else:
        heat_island = NEUTRAL_SPATIAL_DEFAULTS['heat_island_index']

    facility_km = entry.get('facility_km')
    medical_access = (
        round(float(np.clip(1.0 - facility_km / 15.0, 0.1, 1.0)), 4)
        if facility_km is not None else NEUTRAL_SPATIAL_DEFAULTS['medical_accessibility']
    )

    return {
        'green_space_ratio': green_space,
        'heat_island_index': heat_island,
        'medical_accessibility': medical_access,
        'spatial_source': 'gis_1km_grid',
        'gis_cell_id': cell_id,
    }


class CommunityRiskService:
    """社区风险评估服务"""
    
    def __init__(self, *, preload_profiles=True):
        # 风险分数归一化参数（使用“超额风险”避免全量顶格）
        self.excess_score_efold = self._read_float_env(
            'COMMUNITY_RISK_EXCESS_EFOLD',
            default=1.2,
            min_value=0.1
        )
        self.baseline_visit_rate = self._read_float_env(
            'COMMUNITY_BASELINE_VISIT_RATE',
            default=0.03,
            min_value=0.001
        )
        self.min_baseline_visits = self._read_float_env(
            'COMMUNITY_MIN_BASELINE_VISITS',
            default=1.0,
            min_value=0.1
        )
        self.max_baseline_visits = self._read_float_env(
            'COMMUNITY_MAX_BASELINE_VISITS',
            default=20.0,
            min_value=1.0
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
        
        self._profiles = None
        self._profile_status = None
        if preload_profiles:
            self._load_community_profiles()

    @property
    def community_profiles(self):
        if self._profiles is None:
            self._load_community_profiles()
        return self._profiles

    @community_profiles.setter
    def community_profiles(self, profiles):
        # 显式注入的档案保留来源状态，离线研究也可替换样本。
        if self._profile_status is None:
            self._load_community_profiles()
        self._profiles = profiles

    @property
    def community_profile_status(self):
        if self._profile_status is None:
            self._load_community_profiles()
        return self._profile_status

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

    def _estimate_baseline_visits(self, population):
        """按人口估算社区日基线门诊，替代固定常数。"""
        try:
            pop = float(population) if population is not None else 100.0
        except (TypeError, ValueError):
            pop = 100.0
        pop = max(10.0, pop)
        estimated = pop * self.baseline_visit_rate
        return float(np.clip(estimated, self.min_baseline_visits, self.max_baseline_visits))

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
        """从输入中提取滞后温度序列，优先使用显式lag字段。"""
        candidate_keys = (
            'lag_temperatures',
            'temperature_lags',
            'temperature_history',
            'historical_temperatures'
        )
        for key in candidate_keys:
            values = weather_data.get(key)
            if not isinstance(values, (list, tuple)) or not values:
                continue
            lag_temps = []
            for value in values:
                try:
                    lag_temps.append(float(value))
                except (TypeError, ValueError):
                    continue
            if not lag_temps:
                continue
            if abs(lag_temps[0] - current_temperature) > 0.01:
                lag_temps.insert(0, current_temperature)
            return lag_temps
        return None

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

    def _collect_medical_counts(self, end_date, window_days, disease_filter='', community_scope=None):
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
            return summary

        try:
            from core.db_models import MedicalRecord
            from core.time_utils import date_to_utc_start, date_to_utc_end
        except Exception:
            return summary

        query = MedicalRecord.query.filter(
            MedicalRecord.visit_time.isnot(None),
            MedicalRecord.visit_time >= date_to_utc_start(start_date),
            MedicalRecord.visit_time <= date_to_utc_end(end_date)
        )
        if disease_filter:
            query = query.filter(MedicalRecord.disease_category == disease_filter)

        if community_scope is not None:
            query = query.filter(MedicalRecord.community.in_(community_scope))
        rows = query.with_entities(MedicalRecord.community).all()
        counts = {}
        total_records = 0
        matched_records = 0
        unmatched_records = 0

        for row in rows:
            total_records += 1
            community = (row.community or '').strip()
            if not community or community not in self.community_profiles:
                unmatched_records += 1
                continue
            counts[community] = counts.get(community, 0) + 1
            matched_records += 1

        summary['counts_by_community'] = counts
        summary['matched_records'] = matched_records
        summary['total_records'] = total_records
        summary['unmatched_records'] = unmatched_records
        return summary
    
    def _load_community_profiles(self):
        """加载社区档案数据。

        Flask 应用上下文中只信任 Community 表。空表或查询失败时保持空集，
        避免内置演示村落被误发布为正式排名。无应用上下文的纯离线运行保留演示档案。
        """
        self._profiles = {}

        if not has_app_context():
            self._setup_default_communities()
            self._profile_status = {
                'available': True,
                'code': 'offline_demo',
                'source': 'built_in_demo_profiles',
                'message': '当前为无 Flask 应用上下文的离线演示档案。',
            }
            return

        try:
            from core.db_models import Community

            communities = Community.query.all()
            if not communities:
                self._profile_status = {
                    'available': False,
                    'code': 'community_table_empty',
                    'source': 'community_table',
                    'message': 'Community 表暂无社区档案，本次不生成社区风险排名。',
                }
                return

            # 先组装局部结果。任一档案读取异常时整批保持为空，避免发布半套排名。
            loaded_profiles = {comm.name: self._profile_from_row(comm) for comm in communities}

            self._profiles = loaded_profiles
            self._profile_status = {
                'available': True,
                'code': 'available',
                'source': 'community_table',
                'message': f'已从 Community 表加载 {len(loaded_profiles)} 个社区档案。',
            }
        except Exception:
            self._profiles = {}
            self._profile_status = {
                'available': False,
                'code': 'community_query_failed',
                'source': 'community_table',
                'message': 'Community 表当前无法读取，本次不生成社区风险排名。',
            }
            current_app.logger.exception('Community 表查询或档案加载失败')

    def _profile_from_row(self, comm):
        population = comm.population or 100
        longitude = comm.longitude
        latitude = comm.latitude
        is_gcj02 = False
        if longitude is None or latitude is None:
            coords = COMMUNITY_COORDS_GCJ.get(comm.name)
            if coords and len(coords) == 2:
                longitude, latitude = coords[0], coords[1]
                is_gcj02 = True
        spatial = _lookup_gis_spatial_attributes(longitude, latitude, is_gcj02=is_gcj02)
        return {
            'id': comm.id,
            'name': comm.name,
            'location': comm.location,
            'latitude': latitude,
            'longitude': longitude,
            'population': population,
            'elderly_ratio': comm.elderly_ratio or 0.2,
            'chronic_disease_ratio': comm.chronic_disease_ratio or 0.15,
            'vulnerability_index': comm.vulnerability_index,
            'risk_level': comm.risk_level,
            'green_space_ratio': spatial['green_space_ratio'],
            'heat_island_index': spatial['heat_island_index'],
            'medical_accessibility': spatial['medical_accessibility'],
            'spatial_source': spatial['spatial_source'],
            'gis_cell_id': spatial['gis_cell_id'],
            'baseline_visits': self._estimate_baseline_visits(population)
        }

    def _setup_default_communities(self):
        """设置默认社区配置"""
        coords_map = dict(COMMUNITY_COORDS_GCJ)
        if has_app_context():
            try:
                app_coords = current_app.config.get('COMMUNITY_COORDS_GCJ') or {}
                coords_map.update(app_coords)
            except Exception:
                pass

        default_communities = [
            {'name': '牛家垄周村', 'population': 132, 'elderly_ratio': 0.67, 'chronic_disease_ratio': 0.1},
            {'name': '岭背徐村', 'population': 89, 'elderly_ratio': 0.45, 'chronic_disease_ratio': 0.12},
            {'name': '徐家湾', 'population': 156, 'elderly_ratio': 0.38, 'chronic_disease_ratio': 0.15},
            {'name': '徐家咀', 'population': 98, 'elderly_ratio': 0.52, 'chronic_disease_ratio': 0.18},
            {'name': '竹峦徐村', 'population': 112, 'elderly_ratio': 0.41, 'chronic_disease_ratio': 0.11},
            {'name': '樟树湾徐村', 'population': 78, 'elderly_ratio': 0.55, 'chronic_disease_ratio': 0.14},
            {'name': '谭家新村', 'population': 145, 'elderly_ratio': 0.35, 'chronic_disease_ratio': 0.09},
            {'name': '新屋汪家', 'population': 92, 'elderly_ratio': 0.48, 'chronic_disease_ratio': 0.16},
        ]
        
        for i, comm in enumerate(default_communities):
            coords = coords_map.get(comm['name'])
            if coords and len(coords) == 2:
                longitude, latitude = coords[0], coords[1]
            else:
                longitude, latitude = None, None
            spatial = _lookup_gis_spatial_attributes(longitude, latitude, is_gcj02=True)
            self._profiles[comm['name']] = {
                'id': i + 1,
                'name': comm['name'],
                'location': f"江西省九江市都昌县{comm['name']}",
                'latitude': latitude,
                'longitude': longitude,
                'population': comm['population'],
                'elderly_ratio': comm['elderly_ratio'],
                'chronic_disease_ratio': comm['chronic_disease_ratio'],
                'green_space_ratio': spatial['green_space_ratio'],
                'heat_island_index': spatial['heat_island_index'],
                'medical_accessibility': spatial['medical_accessibility'],
                'spatial_source': spatial['spatial_source'],
                'gis_cell_id': spatial['gis_cell_id'],
                'baseline_visits': self._estimate_baseline_visits(comm['population'])
            }
    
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
        # 获取各因子值
        elderly_ratio = community_data.get('elderly_ratio', 0.2)
        chronic_ratio = community_data.get('chronic_disease_ratio', 0.15)
        green_ratio = community_data.get('green_space_ratio', 0.1)
        heat_island = community_data.get('heat_island_index', 0.5)
        medical_access = community_data.get('medical_accessibility', 0.5)
        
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
            'interpretation': f'该社区脆弱性指数为{vi:.2f}，{level}。'
                            f'主要因素：老龄率贡献{breakdown["elderly_contribution"]:.2f}，'
                            f'慢病率贡献{breakdown["chronic_contribution"]:.2f}'
        }
    
    def calculate_community_risk_score(self, community_name, weather_rr, target_date=None):
        """
        计算社区风险得分
        
        公式: RiskScore_c(t) = MacroRR(t) × VI_c × BaselineRate_c
        
        参数:
        - community_name: 社区名称
        - weather_rr: 宏观天气相对风险
        - target_date: 目标日期
        
        返回:
        - risk_score: 风险得分
        - details: 详细信息
        """
        if community_name not in self.community_profiles:
            return {'error': f'社区 {community_name} 未找到'}
        
        profile = self.community_profiles[community_name]
        
        # 计算VI
        vi_result = self.calculate_vulnerability_index(profile)
        vi = vi_result['vulnerability_index']
        
        # 获取基线门诊率
        baseline_rate = profile.get('baseline_visits', 5)
        
        # 标准化输入RR，避免非数值污染
        try:
            weather_rr = float(weather_rr)
        except (TypeError, ValueError):
            weather_rr = 1.0
        weather_rr = max(0.01, weather_rr)

        # 计算风险得分（总量）、人均超额风险强度（与人口规模解耦）与预期额外就诊人次
        risk_score = weather_rr * vi * baseline_rate
        excess_intensity = max(weather_rr - 1.0, 0.0) * vi
        expected_excess_visits = excess_intensity * baseline_rate

        # 标准化到0-100（按人均超额风险强度映射，避免小村天然低分、大村顶格）
        normalized_score = self._normalize_excess_risk(excess_intensity)

        # 保留本次计算使用的原始浮点值，供 API 使用者独立回算。
        # 页面展示时可以四舍五入，计算对象本身不做提前截断。
        hazard_formula = {
            'expression': (
                'Intensity=max(WeatherRR-1,0)×VI; '
                'Hazard=clip((1-exp(-Intensity/Efold))×100,0,100); '
                'ExcessVisits=Intensity×BaselineVisits'
            ),
            'weather_rr': weather_rr,
            'vi': vi,
            'baseline_visits': baseline_rate,
            'excess_intensity': excess_intensity,
            'excess': expected_excess_visits,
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
            'risk_score': round(risk_score, 2),
            'normalized_score': round(normalized_score, 1),
            'risk_level': risk_level,
            'color': color,
            'components': {
                'weather_rr': round(weather_rr, 3),
                'vulnerability_index': vi,
                'baseline_rate': baseline_rate,
                'excess_intensity': round(excess_intensity, 3),
                'excess_risk_score': round(expected_excess_visits, 2)
            },
            'hazard_formula': hazard_formula,
            'vi_details': vi_result,
            'population': profile.get('population', 0),
            'elderly_ratio': profile.get('elderly_ratio', 0),
            'chronic_disease_ratio': profile.get('chronic_disease_ratio', 0),
            'spatial_source': profile.get('spatial_source', 'neutral_default'),
            'gis_cell_id': profile.get('gis_cell_id'),
            'expected_excess_visits': round(expected_excess_visits, 1)
        }
    
    def generate_community_risk_map(self, weather_data, target_date=None, window_days=DEFAULT_WINDOW_DAYS, disease_filter='', community_scope=None):
        """
        生成社区风险地图数据（学术增强版）。

        主要输出：
        1) 天气驱动风险（DLNM RR）
        2) 历史负担校准（SIR + 95%CI + 经验贝叶斯平滑）
        3) 不确定性（CI宽度 + RR>1概率）
        4) 空间热点显著性（Gi* 近似）
        5) 0-4等级风险与 Impact×Likelihood 矩阵
        """
        from services.dlnm_risk_service import get_dlnm_service

        temperature = parse_finite_number(weather_data.get('temperature')) if isinstance(weather_data, dict) else None
        if temperature is None:
            raise ValueError('社区风险评估需要有效气温')

        # 命令或请求期间仍可增改社区，每次计算前刷新档案，
        # 避免新社区病历被旧内存清单误判为“未匹配”。
        if has_app_context():
            self._load_community_profiles()

        try:
            from core.time_utils import today_local
        except Exception:
            today_local = lambda: datetime.now().date()  # noqa: E731

        dlnm = get_dlnm_service()
        window_days = clamp_window_days(window_days or DEFAULT_WINDOW_DAYS)
        if target_date is None:
            target_date = today_local()

        # 1) 天气宏观风险（DLNM）
        lag_temperatures = self._extract_lag_temperatures(weather_data, temperature)
        if lag_temperatures:
            macro_rr, _ = dlnm.calculate_rr(temperature, lag_temperatures=lag_temperatures)
        else:
            macro_rr, _ = dlnm.calculate_rr(temperature)

        # 2) 计算天气驱动风险底图
        community_risks = []
        for name, profile in self.community_profiles.items():
            if community_scope is not None and name not in community_scope:
                continue
            risk = self.calculate_community_risk_score(name, macro_rr, target_date)
            risk['latitude'] = profile.get('latitude')
            risk['longitude'] = profile.get('longitude')
            risk['green_space_ratio'] = profile.get('green_space_ratio', NEUTRAL_SPATIAL_DEFAULTS['green_space_ratio'])
            risk['heat_island_index'] = profile.get('heat_island_index', NEUTRAL_SPATIAL_DEFAULTS['heat_island_index'])
            risk['medical_accessibility'] = profile.get('medical_accessibility', NEUTRAL_SPATIAL_DEFAULTS['medical_accessibility'])
            risk['spatial_source'] = profile.get('spatial_source', NEUTRAL_SPATIAL_DEFAULTS['spatial_source'])
            risk['gis_cell_id'] = profile.get('gis_cell_id')
            community_risks.append(risk)

        if not community_risks:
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
                    'high_risk_count': 0,
                    'medium_risk_count': 0,
                    'low_risk_count': 0,
                    'total_expected_excess': 0,
                    'historical_component_available': False,
                    'risk_weights': {},
                    'baseline_rate_per_person_day': None,
                    'median_uncertainty_index': None,
                },
                'macro_weather': {
                    'temperature': temperature,
                    'rr': round(macro_rr, 3),
                    'lag_temperatures_used': len(lag_temperatures) if lag_temperatures else 0
                },
                'impact_likelihood_matrix': {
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

        # 3) 相对指数与分位（原有字段兼容）
        risk_scores = np.array([float(item.get('risk_score', 0.0)) for item in community_risks], dtype=float)
        mean_score = float(np.mean(risk_scores)) if risk_scores.size else 0.0
        raw_percentiles = percentile_ranks({
            item['community']: float(item.get('risk_score', 0.0))
            for item in community_risks
        })
        for item in community_risks:
            score = float(item.get('risk_score', 0.0))
            item['relative_index'] = round((score / mean_score * 100.0), 1) if mean_score > 0 else 100.0
            item['percentile_rank'] = round(raw_percentiles.get(item['community'], 0.0), 1)

        # 4) 当前范围的病例负担、分位与空间热点
        medical_summary = self._collect_medical_counts(
            target_date, window_days, disease_filter=disease_filter, community_scope=community_scope
        )
        history = calculate_community_history(
            community_risks,
            medical_summary['counts_by_community'],
            matched_records=medical_summary['matched_records'],
            window_days=medical_summary['window_days'],
        )

        # 5) SVI-like 多主题脆弱性（灵感来自 CDC SVI）
        sensitivity_raw = {}
        exposure_raw = {}
        adaptive_gap_raw = {}
        for item in community_risks:
            name = item['community']
            elderly = float(item.get('elderly_ratio') or 0.0)
            chronic = float(item.get('chronic_disease_ratio') or 0.0)
            heat_island = float(item.get('heat_island_index') or 0.0)
            green_space = float(item.get('green_space_ratio') or 0.0)
            medical_access = float(item.get('medical_accessibility') or 0.0)
            sensitivity_raw[name] = 0.6 * elderly + 0.4 * chronic
            exposure_raw[name] = heat_island
            adaptive_gap_raw[name] = 0.5 * (1.0 - green_space) + 0.5 * (1.0 - medical_access)

        sensitivity_pct = percentile_ranks(sensitivity_raw)
        exposure_pct = percentile_ranks(exposure_raw)
        adaptive_gap_pct = percentile_ranks(adaptive_gap_raw)
        spatial_uniform = (
            len(set(exposure_raw.values())) <= 1
            and len(set(adaptive_gap_raw.values())) <= 1
        )
        svi_weights = (
            {'sensitivity': 1.0, 'exposure': 0.0, 'adaptive_gap': 0.0}
            if spatial_uniform
            else {'sensitivity': 0.40, 'exposure': 0.25, 'adaptive_gap': 0.35}
        )

        # 6) 风险综合：天气危险度 + 脆弱性 + 历史负担
        matrix_impact_levels = ['low', 'medium', 'high', 'very_high']
        matrix_likelihood_levels = ['low', 'medium', 'high', 'very_high']
        matrix_counts = {
            impact: {likelihood: 0 for likelihood in matrix_likelihood_levels}
            for impact in matrix_impact_levels
        }
        impact_rank = {name: idx + 1 for idx, name in enumerate(matrix_impact_levels)}
        likelihood_rank = {name: idx + 1 for idx, name in enumerate(matrix_likelihood_levels)}

        for item in community_risks:
            name = item['community']
            item.update(history.by_community[name])
            svi_percentile = (
                svi_weights['sensitivity'] * sensitivity_pct.get(name, 0.0)
                + svi_weights['exposure'] * exposure_pct.get(name, 0.0)
                + svi_weights['adaptive_gap'] * adaptive_gap_pct.get(name, 0.0)
            )
            hazard_pct = float(item.get('normalized_score') or 0.0)
            burden = item['burden_percentile']
            if history.available:
                risk_weights = {'weather': 0.45, 'svi': 0.35, 'burden': 0.20}
            else:
                # 历史分量缺失时，把可用权重 0.45/0.35 重新归一化到总和 1。
                risk_weights = {'weather': 0.5625, 'svi': 0.4375, 'burden': 0.0}
            # 不再用 0.93 折减高不确定性小社区风险分，改为显式标记供核查。
            uncertainty_penalty = 1.0
            high_uncertainty_flag = bool(
                item.get('uncertainty_index') is not None
                and float(item['uncertainty_index']) >= 70
            )

            weather_contribution = risk_weights['weather'] * hazard_pct
            svi_contribution = risk_weights['svi'] * svi_percentile
            burden_contribution = risk_weights['burden'] * (burden or 0.0)
            pre_penalty_total = weather_contribution + svi_contribution + burden_contribution
            risk_index = pre_penalty_total * uncertainty_penalty
            risk_index = float(np.clip(risk_index, 0.0, 100.0))

            heatrisk_level, heatrisk_label, heatrisk_color = self._heatrisk_level_from_index(risk_index)

            impact_score = min(
                100.0,
                risk_index * 0.75 + float(item.get('expected_excess_visits') or 0.0) * 6.0
            )
            impact_bucket = self._to_four_level_bucket(impact_score)
            if history.available:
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
            item['burden_percentile'] = round(float(burden), 1) if burden is not None else None
            item['weather_hazard_score'] = round(hazard_pct, 1)
            item['uncertainty_penalty'] = uncertainty_penalty
            item['high_uncertainty_flag'] = high_uncertainty_flag
            item['svi_weights'] = svi_weights
            item['risk_weights'] = risk_weights
            item['risk_contributions'] = {
                'weather': round(weather_contribution, 2),
                'svi': round(svi_contribution, 2),
                'burden': round(burden_contribution, 2),
                'before_penalty': round(pre_penalty_total, 2),
                'after_penalty': round(risk_index, 2),
            }
            item['risk_index'] = round(risk_index, 1)
            item['heatrisk_level'] = heatrisk_level
            item['heatrisk_label'] = heatrisk_label
            item['heatrisk_color'] = heatrisk_color
            item['impact_bucket'] = impact_bucket
            item['likelihood_bucket'] = likelihood_bucket
            item['matrix_score'] = matrix_score

        # 按综合风险排序
        rankings = sorted(
            community_risks,
            key=lambda row: float(row.get('risk_index') or row.get('normalized_score') or 0.0),
            reverse=True
        )
        for idx, row in enumerate(rankings, start=1):
            row['rank'] = idx

        # GeoJSON
        geojson_features = []
        for row in rankings:
            feature = {
                'type': 'Feature',
                'geometry': (
                    {
                        'type': 'Point',
                        'coordinates': [row['longitude'], row['latitude']]
                    }
                    if row.get('longitude') is not None and row.get('latitude') is not None
                    else None
                ),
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
                    'weather_hazard_score': row.get('weather_hazard_score', row.get('normalized_score', 0.0)),
                    'historical_component_available': row.get('historical_component_available', False),
                    'burden_percentile': row.get('burden_percentile'),
                    'uncertainty_penalty': row.get('uncertainty_penalty', 1.0),
                    'high_uncertainty_flag': row.get('high_uncertainty_flag', False),
                    'spatial_source': row.get('spatial_source', NEUTRAL_SPATIAL_DEFAULTS['spatial_source']),
                    'gis_cell_id': row.get('gis_cell_id'),
                    'risk_weights': row.get('risk_weights', {}),
                    'risk_contributions': row.get('risk_contributions', {}),
                    'hazard_formula': row.get('hazard_formula', {}),
                    'heatrisk_level': row.get('heatrisk_level', 0),
                    'uncertainty_index': row.get('uncertainty_index'),
                    'hotspot_category': row.get('hotspot_category', '数据不足'),
                    'hotspot_q': row.get('hotspot_q')
                }
            }
            geojson_features.append(feature)

        map_data = {
            'type': 'FeatureCollection',
            'features': geojson_features
        }

        management_suggestions = self._generate_management_suggestions(rankings[:5], temperature)

        heatrisk_counts = {str(level): 0 for level in range(5)}
        for row in rankings:
            level_key = str(int(row.get('heatrisk_level', 0)))
            heatrisk_counts[level_key] = heatrisk_counts.get(level_key, 0) + 1

        data_coverage_ratio = (
            medical_summary['matched_records'] / medical_summary['total_records']
            if medical_summary['total_records'] > 0 else None
        )

        layers = {
            'risk_index': [
                {'community': row['community'], 'value': row.get('risk_index', 0.0)}
                for row in rankings
            ],
            'vulnerability': [
                {'community': row['community'], 'value': row.get('svi_percentile', 0.0)}
                for row in rankings
            ],
            'uncertainty': [
                {'community': row['community'], 'value': row.get('uncertainty_index')}
                for row in rankings
            ],
            'hotspot': [
                {
                    'community': row['community'],
                    'category': row.get('hotspot_category', '数据不足'),
                    'q_value': row.get('hotspot_q')
                }
                for row in rankings
            ]
        }

        # 7) 公平性分层（按 SVI-like 分位分层）
        strata_map = {'Q1': [], 'Q2': [], 'Q3': [], 'Q4': []}
        for row in rankings:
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
        ]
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
            row for row in rankings
            if float(row.get('svi_percentile') or 0.0) >= 75.0
            and (
                float(row.get('risk_index') or 0.0) >= 60.0
                or int(row.get('heatrisk_level') or 0) >= 3
            )
        ]
        if not priority_candidates:
            priority_candidates = sorted(
                rankings,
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
                'uncertainty_index': (
                    round(float(row['uncertainty_index']), 1)
                    if row.get('uncertainty_index') is not None else None
                ),
                'recommended_action': action
            })
        equity_priority_count = len(priority_rows)

        return {
            'map_data': map_data,
            'rankings': [
                {
                    'rank': row['rank'],
                    'community': row['community'],
                    'latitude': row.get('latitude'),
                    'longitude': row.get('longitude'),
                    'risk_score': row['normalized_score'],
                    'risk_level': row['risk_level'],
                    'population': row['population'],
                    'elderly_ratio': row.get('elderly_ratio'),
                    'chronic_disease_ratio': row.get('chronic_disease_ratio'),
                    'vulnerability_index': row['components'].get('vulnerability_index'),
                    'expected_excess_visits': row['expected_excess_visits'],
                    'relative_index': row.get('relative_index', 100.0),
                    'percentile_rank': row.get('percentile_rank', 0.0),
                    'risk_index': row.get('risk_index', row.get('normalized_score', 0.0)),
                    'weather_hazard_score': row.get('weather_hazard_score', row.get('normalized_score', 0.0)),
                    'historical_component_available': row.get('historical_component_available', False),
                    'burden_percentile': row.get('burden_percentile'),
                    'uncertainty_penalty': row.get('uncertainty_penalty', 1.0),
                    'high_uncertainty_flag': row.get('high_uncertainty_flag', False),
                    'spatial_source': row.get('spatial_source', NEUTRAL_SPATIAL_DEFAULTS['spatial_source']),
                    'gis_cell_id': row.get('gis_cell_id'),
                    'svi_weights': row.get('svi_weights', {}),
                    'risk_weights': row.get('risk_weights', {}),
                    'risk_contributions': row.get('risk_contributions', {}),
                    'hazard_formula': row.get('hazard_formula', {}),
                    'heatrisk_level': row.get('heatrisk_level', 0),
                    'heatrisk_label': row.get('heatrisk_label', '最小'),
                    'heatrisk_color': row.get('heatrisk_color', '#16a34a'),
                    'svi_percentile': row.get('svi_percentile', 0.0),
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
                    'hotspot_q': row.get('hotspot_q'),
                    'impact_bucket': row.get('impact_bucket', 'low'),
                    'likelihood_bucket': row.get('likelihood_bucket', 'low'),
                    'matrix_score': row.get('matrix_score', 1),
                    'equity_stratum': row.get('equity_stratum', 'Q1')
                }
                for row in rankings
            ],
            'summary': {
                'total_communities': len(rankings),
                'high_risk_count': sum(1 for row in rankings if row['risk_level'] == '高风险'),
                'medium_risk_count': sum(1 for row in rankings if row['risk_level'] == '中风险'),
                'low_risk_count': sum(1 for row in rankings if row['risk_level'] == '低风险'),
                'total_expected_excess': sum(row['expected_excess_visits'] for row in rankings),
                'analysis_date': str(target_date),
                'window_days': history.window_days,
                'disease_filter': disease_filter or '',
                'matched_records': medical_summary['matched_records'],
                'total_records': medical_summary['total_records'],
                'unmatched_records': medical_summary['unmatched_records'],
                'historical_component_available': history.available,
                'risk_weights': rankings[0].get('risk_weights', {}) if rankings else {},
                'data_coverage_ratio': round(data_coverage_ratio, 4) if data_coverage_ratio is not None else None,
                'baseline_rate_per_person_day': round(history.baseline_rate_per_person_day, 8) if history.available else None,
                'median_uncertainty_index': history.median_uncertainty_index,
                'heatrisk_counts': heatrisk_counts,
                'hotspot_counts': history.hotspot_counts,
                'equity_priority_count': equity_priority_count
            },
            'macro_weather': {
                'temperature': temperature,
                'rr': round(macro_rr, 3),
                'lag_temperatures_used': len(lag_temperatures) if lag_temperatures else 0
            },
            'impact_likelihood_matrix': {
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
                (
                    '天气危险度上游公式：Intensity=max(Weather RR-1, 0)×VI；'
                    'Hazard=clip((1-exp(-Intensity/Efold))×100, 0, 100)；'
                    'ExcessVisits=Intensity×BaselineVisits。'
                    '危险度按人均超额强度计算，与人口规模解耦；默认 Efold=1.2。'
                ),
                (
                    '社区风险=天气危险度(45%)+SVI-like脆弱性(35%)+历史负担(20%)；'
                    '高不确定性样本不再乘以折减系数，改为标记 high_uncertainty_flag 提示人工核查。'
                    if history.available else
                    '本次没有可匹配的历史病例分量；社区风险使用天气危险度(56.25%)+'
                    'SVI-like脆弱性(43.75%)，不使用历史不确定性惩罚。'
                ),
                (
                    '空间属性优先按坐标匹配都昌县 1km MODIS/工作台网格，未命中时使用固定中性常量；'
                    '当所有社区暴露与适应缺口相同时，SVI 权重自动归一到敏感性主题。'
                ),
                (
                    '历史负担采用门诊记录 O/E + Byar Poisson 95%CI，并使用 Marshall/Clayton-Kaldor 矩估计经验贝叶斯平滑。'
                    if history.available else
                    '门诊记录 O/E、95%CI、平滑 O/E、P(O/E>1)、历史负担与不确定性保持为空，等待可匹配病例数据。'
                ),
                '有历史分量时同时展示 CI 宽度与 P(O/E>1) 概率，零观察采用 Gamma(1,1) 后验上界。',
                (
                    '空间热点采用 Getis-Ord Gi* 并经 Benjamini-Hochberg FDR 校正（q≤0.05/0.01）。'
                    if history.available else
                    '历史病例分量缺失时不计算空间热点显著性，相关字段显示数据不足。'
                ),
                (
                    '行动优先级使用 Impact×Likelihood 四级矩阵（1-16分）支持人工分流、核查与行动排序。'
                    if history.available else
                    '历史概率缺失时不生成 Impact×Likelihood 分值；综合风险仅用于人工分流、核查与行动排序。'
                ),
                '公平性分层按脆弱性分位(Q1-Q4)聚合，优先识别“高脆弱+高风险”社区。'
            ],
            'management_suggestions': management_suggestions
        }
    
    def _generate_management_suggestions(self, high_risk_communities, temp):
        """生成管控建议（医生端）"""
        suggestions = []
        
        # 资源调度建议
        if len(high_risk_communities) >= 3:
            suggestions.append({
                'category': '资源调配',
                'priority': 'high',
                'advice': f'建议向 {high_risk_communities[0]["community"]}、{high_risk_communities[1]["community"]} 等高风险社区增派医疗资源',
                'target_communities': [c['community'] for c in high_risk_communities[:3]]
            })
        
        # 巡访建议
        for comm in high_risk_communities[:3]:
            if comm.get('elderly_ratio', 0) > 0.4:
                suggestions.append({
                    'category': '健康巡访',
                    'priority': 'high',
                    'advice': f'{comm["community"]} 老龄化程度高({comm["elderly_ratio"]*100:.0f}%)，建议加强独居老人巡访',
                    'target_communities': [comm['community']]
                })
        
        # 温度相关建议
        if temp > 32:
            suggestions.append({
                'category': '防暑措施',
                'priority': 'high',
                'advice': '高温天气，建议在高风险社区开放避暑点、发放防暑物资',
                'target_communities': [c['community'] for c in high_risk_communities]
            })
        elif temp < 5:
            suggestions.append({
                'category': '防寒措施',
                'priority': 'high',
                'advice': '低温天气，建议检查高风险社区供暖情况、关注独居老人',
                'target_communities': [c['community'] for c in high_risk_communities]
            })
        
        # 门诊准备
        total_excess = sum(c.get('expected_excess_visits', 0) for c in high_risk_communities)
        if total_excess > 10:
            suggestions.append({
                'category': '门诊准备',
                'priority': 'medium',
                'advice': f'预计高风险社区额外增加约 {total_excess:.0f} 人次就诊，建议门诊做好准备',
                'target_communities': [c['community'] for c in high_risk_communities]
            })
        
        if not suggestions:
            suggestions.append({
                'category': '常规管理',
                'priority': 'low',
                'advice': '各社区风险处于正常水平，保持常规健康管理工作',
                'target_communities': []
            })
        
        return suggestions
    
    def get_community_profile(self, community_name):
        """按名称获取一个档案，已加载全表时复用同一批数据。"""
        if self._profiles is None and has_app_context():
            from core.db_models import Community

            try:
                row = Community.query.filter_by(name=community_name).first()
                profile = self._profile_from_row(row) if row is not None and row.name == community_name else None
            except Exception:
                current_app.logger.exception('Community 表单个档案读取失败')
                return None
        else:
            profile = self.community_profiles.get(community_name)
        if profile is None:
            return None
        return {**profile, 'vulnerability_details': self.calculate_vulnerability_index(profile)}

    def get_all_communities(self):
        """获取所有社区列表"""
        communities = []
        for name, profile in self.community_profiles.items():
            vi_result = self.calculate_vulnerability_index(profile)
            communities.append({
                'name': name,
                'population': profile.get('population', 0),
                'elderly_ratio': profile.get('elderly_ratio', 0),
                'chronic_disease_ratio': profile.get('chronic_disease_ratio', 0),
                'vulnerability_index': vi_result['vulnerability_index'],
                'vulnerability_level': vi_result['level']
            })
        
        # 按VI排序
        return sorted(communities, key=lambda x: x['vulnerability_index'], reverse=True)


_offline_community_service = None


def get_community_service():
    """社区档案属于当前请求或命令的应用上下文，离线演示使用独立实例。"""
    if has_app_context():
        if 'community_risk_service' not in g:
            g.community_risk_service = CommunityRiskService(preload_profiles=False)
        return g.community_risk_service

    global _offline_community_service
    if _offline_community_service is None:
        _offline_community_service = CommunityRiskService()
    return _offline_community_service


# 测试代码
if __name__ == '__main__':
    print("=" * 60)
    print("社区风险评估服务测试")
    print("=" * 60)
    
    service = CommunityRiskService()
    
    print("\n所有社区列表:")
    communities = service.get_all_communities()
    for comm in communities:
        print(f"  {comm['name']}: VI={comm['vulnerability_index']:.2f}, "
              f"老龄率={comm['elderly_ratio']*100:.0f}%, "
              f"级别={comm['vulnerability_level']}")
    
    print("\n社区风险地图生成测试:")
    weather = {'temperature': 35, 'humidity': 80, 'aqi': 120}
    result = service.generate_community_risk_map(weather)
    
    print(f"\n风险摘要:")
    print(f"  高风险社区: {result['summary']['high_risk_count']} 个")
    print(f"  中风险社区: {result['summary']['medium_risk_count']} 个")
    print(f"  低风险社区: {result['summary']['low_risk_count']} 个")
    
    print("\n风险排名Top 3:")
    for r in result['rankings'][:3]:
        print(f"  {r['rank']}. {r['community']}: "
              f"风险分数={r['risk_score']}, {r['risk_level']}")
    
    print("\n管控建议:")
    for s in result['management_suggestions']:
        print(f"  [{s['priority']}] {s['category']}: {s['advice']}")


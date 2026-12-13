# -*- coding: utf-8 -*-
"""
DLNM风险函数服务 - 分布式滞后非线性模型
实现温度×滞后→RR风险曲面的计算

核心思想：
log(E[Y_t]) = α + cb(Temp_t, lag) + s(time) + DOW + confounders

关键输出：
- MMT/Topt（风险最低温度）
- 累积RR（热端短滞后、冷端长滞后）
- AF/AN（可归因比例/病例数）

更新说明 (2025-01):
- 整合文献参数进行平滑校准
- 添加RR上限防止小样本极端值
- 基于多中心研究的年龄/病种修正系数
"""
import pandas as pd
import numpy as np
from datetime import date
from hashlib import sha256
from itertools import islice
from numbers import Integral, Real
import json
import logging
import math
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)
_AR1_SHA256 = "d6cc1f1e91a0d5c123672a2cb63a0bbd3e7acb3a952c075a3e847617df676c72"


# ============================================================
# 文献参数 - 基于中国南方亚热带地区多中心研究
# 主要来源: Zeng2016, Huang2015, Yang2012, Wu2025, Zhao2019
# ============================================================
LITERATURE_PRIORS = {
    # MMT先验 (江西都昌县，中部亚热带)
    'mmt': {
        'range': (20.0, 26.0),  # 可接受范围
        'typical': 23.0,        # 典型值
        'morbidity_respiratory': 15.2,  # 呼吸系统门诊最适温度
    },

    # 冷效应RR (累积滞后)
    'cold_rr': {
        'p1': {'typical': 1.60, 'range': (1.35, 1.90)},   # 极端冷
        'p5': {'typical': 1.45, 'range': (1.25, 1.70)},
        'p10': {'typical': 1.35, 'range': (1.20, 1.55)},  # 中度冷
        'p25': {'typical': 1.20, 'range': (1.10, 1.35)},
    },

    # 热效应RR (累积滞后)
    'heat_rr': {
        'p75': {'typical': 1.02, 'range': (1.00, 1.06)},
        'p90': {'typical': 1.06, 'range': (1.02, 1.10)},  # 中度热
        'p95': {'typical': 1.08, 'range': (1.03, 1.15)},
        'p99': {'typical': 1.15, 'range': (1.09, 1.22)},  # 极端热
    },

    # RR上限 (防止小样本极端值)
    'rr_caps': {
        'single_day_morbidity': 2.2,  # 单日门诊RR上限
        'single_day_mortality': 1.8,  # 单日死亡RR上限
        'cumulative_morbidity': 3.5,  # 累积门诊RR上限
        'cumulative_mortality': 3.0,  # 累积死亡RR上限
    },

    # 滞后权重 (文献标准化权重)
    'lag_weights': {
        'heat': [0.40, 0.25, 0.15, 0.10, 0.05, 0.03, 0.015, 0.005],  # lag 0-7, 热效应前置
        'cold': [0.03, 0.05, 0.07, 0.09, 0.10, 0.10, 0.10, 0.09,
                 0.08, 0.07, 0.06, 0.05, 0.04, 0.03, 0.04],  # lag 0-14, 冷效应延迟
    },

    # 年龄修正系数 (相对18-64岁基线)
    'age_modifiers': {
        '60-74': {'cold': 1.37, 'heat': 1.18},
        '75+': {'cold': 1.54, 'heat': 2.09},
    },

    # 病种专项RR (基于广州、东莞等研究)
    'disease_rr': {
        'respiratory': {
            'cold_rr': 1.35,  # p1 vs p10, 广州
            'heat_rr': 1.30,  # p99 vs p90
            'cold_sensitivity': 1.5,
            'heat_sensitivity': 1.3,
            'optimal_temp': 15.2,
        },
        'cardiovascular': {
            'cold_rr': 1.24,  # CVD
            'heat_rr': 1.21,
            'hot_night_rr': 1.34,  # HNE
            'cold_sensitivity': 1.3,
            'heat_sensitivity': 1.4,
            'hot_night_sensitivity': 1.6,
        },
        'digestive': {
            'heat_rr': 1.15,  # 菌痢/腹泻
            'cold_sensitivity': 0.9,
            'heat_sensitivity': 1.4,
        },
    },

    # 热夜阈值
    'hot_night': {
        'threshold_percentile': 90,  # NH90th
        'fixed_threshold': 25.0,     # 热带夜定义
    },
}


def parse_dlnm_temperature(value):
    """与天气接口共用的物理范围。非法历史读数留空，不代表零度。"""
    if value is None or isinstance(value, (bool, np.bool_, bytes, bytearray, np.ndarray)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and -90.0 <= number <= 60.0 else None


def _to_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    try:
        text = str(value).strip().lower()
    except Exception:
        return default
    if text in ('1', 'true', 't', 'yes', 'y', 'on'):
        return True
    if text in ('0', 'false', 'f', 'no', 'n', 'off'):
        return False
    return default


class DLNMRiskService:
    """DLNM分布式滞后非线性模型服务

    整合本地数据训练与文献先验的混合模型。
    当本地样本量不足时，自动向文献先验靠拢。
    """

    def __init__(self, literature_weight=0.5, use_profile=None, profile_path=None):
        """
        初始化DLNM服务

        参数:
        - literature_weight: 文献先验权重 (0-1)
          0 = 完全使用本地数据
          1 = 完全使用文献参数
          0.5 = 平衡混合 (默认，推荐用于小样本)
        """
        self.model_trained = False
        self.risk_surface = None  # 温度-滞后风险曲面
        self.mmt = None  # 曲线最低点对应的参考温度，结局口径由模型元数据给出
        self.temperature_rr = {}  # 温度-RR映射
        self.lag_weights = {}  # 滞后权重
        self.percentiles = {}  # 温度分位数
        self.disease_specific_rr = {}  # 病种专项RR
        self.seasonal_baseline = {}  # 季节基线
        # hot night threshold (optional)
        self.tmin_p90 = None
        self.profile_loaded = False
        self.profile_name = None
        self.curve_is_cumulative = False
        self.model_profile_metrics = {}
        self.mmt_boundary_flag = False
        self.outcome_scope = 'untrained'
        self.baseline_outcome_scope = 'unavailable'
        self.is_cases_60plus_aligned = False
        self.outcome_lineage = {}
        self._profile_temp_grid = None
        self._profile_rr_grid = None
        self._profile_rr_low_grid = None
        self._profile_rr_high_grid = None

        # 模型参数
        self.max_lag = 7  # 最大滞后天数 (热效应)
        self.max_lag_cold = 14  # 冷效应最大滞后
        self.temp_knots = 5  # 温度样条节点数
        self.lag_knots = 3  # 滞后样条节点数

        # 文献先验权重 (用于平滑小样本估计)
        self.literature_weight = literature_weight
        self.literature_priors = LITERATURE_PRIORS

        # RR上限
        self.rr_cap_single = LITERATURE_PRIORS['rr_caps']['single_day_morbidity']
        self.rr_cap_cumulative = LITERATURE_PRIORS['rr_caps']['cumulative_morbidity']
        default_profile = Path(__file__).resolve().parents[1] / 'data' / 'models' / 'final_single_model_ar1_profile.json'
        self.profile_path = Path(
            profile_path or os.getenv('DLNM_PROFILE_PATH', str(default_profile))
        )
        env_use_profile = os.getenv('DLNM_USE_PROFILE')
        self.use_profile = _to_bool(env_use_profile, True) if use_profile is None else bool(use_profile)

        # 本地数据样本量记录 (用于动态调整权重)
        self.sample_counts = {}

        # 网站只读取曲线配置，构造服务不会自动寻找病历、日表或触发训练。
        self.weather_df = pd.DataFrame()
        self.elderly_daily_visits = pd.DataFrame()
        self.daily_visits = pd.DataFrame()
        self.medical_df = pd.DataFrame()
        self.model_source = 'unavailable'
        if self.use_profile:
            self._load_calibrated_profile()

    def _load_calibrated_profile(self):
        """验证单个 JSON 曲线后再启用，不从其他来源临时训练代替。"""
        def finite(value):
            return type(value) in (int, float) and math.isfinite(value)

        try:
            if not self.profile_path.is_file() or self.profile_path.suffix.lower() != '.json':
                return False
            payload = self.profile_path.read_bytes().replace(b'\r\n', b'\n')
            profile = json.loads(payload)
            if not isinstance(profile, dict):
                return False
            profile_name = profile.get('name', 'external_profile')
            version = str(profile.get('version', ''))
            if (not isinstance(profile_name, str) or not re.fullmatch(r'[A-Za-z][\w.-]{0,79}', profile_name, re.ASCII)
                    or not re.fullmatch(r'[\w.-]{0,64}', version, re.ASCII)):
                return False
            # 内置 AR1 是冻结产物，换文件不能沿用旧名和旧口径。
            is_legacy = profile_name == 'final_single_model_ar1'
            if is_legacy or self.profile_path.name == 'final_single_model_ar1_profile.json':
                if sha256(payload).hexdigest() != _AR1_SHA256:
                    return False
            curve = profile.get('curve')
            if not isinstance(curve, list) or len(curve) < 2 or not isinstance(curve[0], dict):
                return False
            columns = set(curve[0])
            if columns not in ({'temp', 'rr'}, {'temp', 'rr', 'rr_low', 'rr_high'}):
                return False
            for point in curve:
                if (not isinstance(point, dict) or set(point) != columns
                        or not all(finite(n) for n in point.values())
                        or not -90 <= point['temp'] <= 60 or point['rr'] <= 0):
                    return False
                if 'rr_low' in columns and not 0 < point['rr_low'] <= point['rr'] <= point['rr_high']:
                    return False
            frame = pd.DataFrame(curve).sort_values('temp')
            if frame['temp'].duplicated().any():
                return False
            low, high = frame['temp'].iloc[0], frame['temp'].iloc[-1]
            mmt = profile.get('mmt')
            if not finite(mmt) or not low <= mmt <= high:
                return False
            bounds = profile.get('interior_bounds_c', {})
            p5, p95 = bounds.get('p5', float(low)), bounds.get('p95', float(high))
            if not finite(p5) or not finite(p95) or p5 >= p95:
                return False
            boundary = _to_bool(profile.get('mmt_boundary_flag'), False)
            caps = profile.get('rr_caps', {})
            single = caps.get('single_day', self.rr_cap_single)
            cumulative = caps.get('cumulative', self.rr_cap_cumulative)
            if not finite(single) or not finite(cumulative) or not 0 < single <= cumulative:
                return False

            # 未标记的旧版曲线按原约定是累积曲线。明确标为逐日的曲线必须携带自己的权重。
            is_cumulative = profile.get('curve_is_cumulative', True)
            if type(is_cumulative) is not bool:
                return False
            lags = {'heat': profile.get('max_lag', self.max_lag),
                    'cold': profile.get('max_lag_cold', self.max_lag_cold)}
            weights = {}
            for side, horizon in lags.items():
                if type(horizon) is not int or horizon < 0:
                    return False
                values = profile.get('lag_weights', {}).get(side)
                if values is None and is_cumulative:
                    continue
                if (not isinstance(values, list) or len(values) != horizon + 1
                        or any(not finite(n) or n < 0 for n in values) or values[0] <= 0
                        or not math.isfinite(math.fsum(values))):
                    return False
                weights[side] = dict(enumerate(values))

            scope = profile.get('outcome_scope') or profile.get('outcome')
            if scope not in {None, 'cases_60plus', 'cases_60plus_dedup', 'elderly_cases', 'elderly_cases_legacy'}:
                return False
            metrics = profile.get('metrics', {})
            safe_metrics = {key: metrics[key] for key in (
                'dispersion', 'ljung_box_p', 'influential_points_n', 'rr_max', 'rr_tail_stable'
            ) if key in metrics and (finite(metrics[key]) or type(metrics[key]) is bool)}

            # 曲线的采样点不是气候观测，不能用其分位数代表本地温度分布。
            self._profile_temp_grid = frame['temp'].to_numpy(dtype=float)
            self._profile_rr_grid = frame['rr'].to_numpy(dtype=float)
            if 'rr_low' in columns:
                self._profile_rr_low_grid = frame['rr_low'].to_numpy(dtype=float)
                self._profile_rr_high_grid = frame['rr_high'].to_numpy(dtype=float)
            self.temperature_rr = dict(zip(self._profile_temp_grid.tolist(), self._profile_rr_grid.tolist()))
            self.mmt = float(mmt)
            self.max_lag, self.max_lag_cold = lags['heat'], lags['cold']
            self.rr_cap_single, self.rr_cap_cumulative = float(single), float(cumulative)
            self.mmt_boundary_flag = bool(boundary or mmt <= p5 + 0.5 or mmt >= p95 - 0.5)
            self.lag_weights = weights
            self.outcome_scope = 'elderly_cases_legacy' if is_legacy else scope or 'unspecified'
            self.is_cases_60plus_aligned = self.outcome_scope in ('cases_60plus', 'cases_60plus_dedup')
            self.outcome_lineage = {
                'outcome_id': 'elderly_cases' if is_legacy else self.outcome_scope,
                'outcome_label': '历史 408 日 elderly_cases 拟合曲线' if is_legacy else self.outcome_scope,
                'aligned_with_cases_60plus': self.is_cases_60plus_aligned,
                'profile_name': profile_name,
                'profile_version': version,
                'note': ('此历史曲线不能替代去重 60 岁及以上门诊日计数。'
                         if is_legacy else '以曲线文件声明的门诊口径为准。'),
            }
            self.profile_name = profile_name
            self.model_profile_metrics = safe_metrics
            self.model_source = 'calibrated_profile'
            self.curve_is_cumulative = is_cumulative
            self.profile_loaded = self.model_trained = True
            return True
        except (OSError, KeyError, TypeError, ValueError, OverflowError, AttributeError, RecursionError):
            logger.warning("曲线文件不可用或未通过格式检查")
            return False

    @classmethod
    def from_daily_aggregates(cls, weather_daily, visits_daily, *, literature_weight=0.5):
        """仅供离线研究。输入须为已核验的天气日表与去重 60+ 门诊日计数。

        限定列，禁止传入个体表。明确的零保留，未上报的日子不补零。
        本入口不会保存参数，不改变网站单例或当前曲线配置。
        """
        def check_dates(frame):
            if frame.empty or not frame.columns.is_unique:
                raise ValueError("日表不能为空或包含重名列")
            data = frame.reset_index(drop=True).copy()
            try:
                # 严格要求自然日，拒绝重复日期和带时刻的歧义记录。
                data['date'] = pd.to_datetime([
                    date.fromisoformat(str(value)) for value in data['date']
                ])
            except (ValueError, TypeError, OverflowError):
                raise ValueError("日表日期须为有效的本地自然日") from None
            if data['date'].duplicated().any():
                raise ValueError("日表日期必须唯一")
            return data.sort_values('date').reset_index(drop=True)

        if not isinstance(weather_daily, pd.DataFrame) or set(weather_daily.columns) not in (
                {'date', 'tmean'}, {'date', 'tmean', 'tmin'}):
            raise ValueError("天气日表只接受日期、日均温和可选的最低温")
        if not isinstance(visits_daily, pd.DataFrame) or set(visits_daily.columns) != {'date', 'cases_60plus_dedup'}:
            raise ValueError("门诊日表只接受日期和去重后的 60 岁及以上日计数")
        if (isinstance(literature_weight, (bool, np.bool_)) or not isinstance(literature_weight, Real)
                or not 0 <= literature_weight <= 1):
            raise ValueError("先验权重必须介于 0 和 1 之间")
        weather = check_dates(weather_daily)
        visits = check_dates(visits_daily).rename(columns={'cases_60plus_dedup': 'visits'})
        for column in ('tmean', 'tmin'):
            if column in weather:
                weather[column] = weather[column].map(parse_dlnm_temperature)
                if weather[column].isna().any():
                    raise ValueError("天气日表中存在无效温度")
        if 'tmin' in weather and (weather['tmin'] > weather['tmean']).any():
            raise ValueError("最低温高于日均温")
        if any(isinstance(n, bool) or not isinstance(n, Integral) or n < 0 for n in visits['visits']):
            raise ValueError("门诊日计数须为非负整数")

        service = cls(literature_weight=literature_weight, use_profile=False)
        service.weather_df = weather
        service.elderly_daily_visits = visits
        service._train_model()
        return service

    def _train_model(self):
        """探索性温度分箱估计，未接入网站默认模型。"""
        merged_df = self._merge_data()
        if (len(merged_df) < 30 or merged_df['tmean'].nunique() < 2
                or not (merged_df['visits'] > 0).any()):
            logger.warning("去重 60+ 有效天气与门诊日汇总不足，未训练模型")
            return

        self._calculate_temperature_percentiles(merged_df)
        if self.percentiles['p5'] >= self.percentiles['p95'] or not self._build_risk_surface(merged_df):
            logger.warning("有效温度跨度或参考温度区间日计数不足，未训练模型")
            return
        self._set_literature_disease_rr()
        self._calculate_seasonal_baseline(merged_df)
        self.model_trained = True
        self.model_source = 'offline_daily_aggregate_exploratory'
        self.curve_is_cumulative = False
        self.outcome_scope = self.baseline_outcome_scope = 'cases_60plus_dedup'
        self.is_cases_60plus_aligned = True
        self.outcome_lineage = {
            'outcome_id': self.outcome_scope,
            'outcome_label': '本地去重 60 岁及以上门诊日计数',
            'aligned_with_cases_60plus': True,
            'note': '离线汇总分析。明确零值保留，未上报日未补零。',
        }
        self.mmt_boundary_flag = bool(
            self.mmt <= self.percentiles['p5'] + 0.5 or self.mmt >= self.percentiles['p95'] - 0.5
        )

    def _merge_data(self):
        """用日历日期定位 lag，缺日不能让相邻两行冒充相邻两天。"""
        weather = self.weather_df.set_index('date')
        visits = self.elderly_daily_visits.set_index('date')
        merged = visits.join(weather, how='inner', validate='one_to_one').sort_index()
        horizon = max(self.max_lag, self.max_lag_cold)
        lag_columns = []
        for lag in range(horizon + 1):
            column = f'tmean_lag{lag}'
            lag_columns.append(column)
            merged[column] = weather['tmean'].reindex(
                merged.index - pd.Timedelta(days=lag)
            ).to_numpy()
        merged = merged.dropna(subset=['visits', *lag_columns]).reset_index()
        merged['month'] = merged['date'].dt.month
        if not merged.empty and 'tmin' in merged:
            self.tmin_p90 = float(merged['tmin'].quantile(0.90))
        return merged

    def _calculate_temperature_percentiles(self, merged_df):
        """计算温度分位数和MMT，整合文献先验"""
        temps = merged_df['tmean'].dropna()

        # 计算分位数
        self.percentiles = {
            'p1': temps.quantile(0.01),
            'p5': temps.quantile(0.05),
            'p10': temps.quantile(0.10),
            'p25': temps.quantile(0.25),
            'p50': temps.quantile(0.50),
            'p75': temps.quantile(0.75),
            'p90': temps.quantile(0.90),
            'p95': temps.quantile(0.95),
            'p99': temps.quantile(0.99),
            'min': temps.min(),
            'max': temps.max(),
            'mean': temps.mean()
        }

        # 探索性估算门诊日计数最低温度分箱的中心。
        local_mmt = None
        temp_bins = pd.cut(merged_df['tmean'], bins=20)
        avg_visits_by_temp = merged_df.groupby(temp_bins, observed=False)['visits'].mean()

        if not avg_visits_by_temp.empty:
            min_visits_bin = avg_visits_by_temp.idxmin()
            if min_visits_bin is not None:
                local_mmt = (min_visits_bin.left + min_visits_bin.right) / 2

        # 文献MMT先验
        lit_mmt = self.literature_priors['mmt']['typical']
        mmt_range = self.literature_priors['mmt']['range']

        # 混合估计: 本地数据 + 文献先验
        if local_mmt is not None:
            # 检查本地MMT是否在合理范围内
            if mmt_range[0] <= local_mmt <= mmt_range[1]:
                # 本地估计合理，按权重混合
                self.mmt = (1 - self.literature_weight) * local_mmt + self.literature_weight * lit_mmt
            else:
                # 本地估计超出范围，更偏向文献值
                print(f"   ⚠️ 本地MMT({local_mmt:.1f}°C)超出文献范围{mmt_range}，向文献值校正")
                self.mmt = 0.3 * local_mmt + 0.7 * lit_mmt
                # 限制在合理范围
                self.mmt = max(mmt_range[0], min(self.mmt, mmt_range[1]))
        else:
            self.mmt = lit_mmt

        # 记录原始本地MMT用于诊断
        self._local_mmt = local_mmt

    def _build_risk_surface(self, merged_df):
        """构建温度-滞后-RR风险曲面"""
        # 使用简化的DLNM方法
        # 计算每个温度区间和滞后天数的相对风险

        temp_bins = np.linspace(self.percentiles['p5'], self.percentiles['p95'], 20)

        # 初始化风险曲面
        horizon = max(self.max_lag, self.max_lag_cold)
        self.risk_surface = np.full((len(temp_bins) - 1, horizon + 1), np.nan)

        # 计算基准（MMT区间）的门诊量
        mmt_mask = (merged_df['tmean'] >= self.mmt - 2) & (merged_df['tmean'] <= self.mmt + 2)
        baseline_visits = merged_df.loc[mmt_mask, 'visits'].mean()
        if not math.isfinite(baseline_visits) or baseline_visits <= 0:
            self.risk_surface = None
            return False

        # 记录MMT区间样本量
        self._mmt_sample_count = mmt_mask.sum()

        # 计算每个温度-滞后组合的RR
        for i in range(len(temp_bins) - 1):
            temp_low, temp_high = temp_bins[i], temp_bins[i+1]
            temp_center = (temp_low + temp_high) / 2

            # 记录该温度区间的样本量
            temp_mask = (merged_df['tmean'] >= temp_low) & (merged_df['tmean'] < temp_high)
            self.sample_counts[float(temp_center)] = int(temp_mask.sum())

            for lag in range(horizon + 1):
                lag_col = f'tmean_lag{lag}'
                if lag_col in merged_df.columns:
                    mask = (merged_df[lag_col] >= temp_low) & (merged_df[lag_col] < temp_high)
                    if mask.sum() > 5:
                        lag_visits = merged_df[mask]['visits'].mean()
                        rr = lag_visits / baseline_visits
                        # 使用文献RR上限
                        self.risk_surface[i, lag] = max(0.5, min(rr, self.rr_cap_single))
                    else:
                        # 样本不足时使用文献先验
                        self.risk_surface[i, lag] = self._get_literature_rr(temp_center)

        # 计算累积RR
        self._calculate_cumulative_rr(temp_bins)

        # 计算滞后权重 (使用文献值)
        self._calculate_lag_weights(merged_df)
        return True

    def _calculate_cumulative_rr(self, temp_bins):
        """计算累积相对风险，整合文献先验平滑"""
        self.cumulative_rr = {}

        for i in range(len(temp_bins) - 1):
            temp_center = (temp_bins[i] + temp_bins[i+1]) / 2

            # 热效应：短滞后（lag 0-3）
            if temp_center > self.mmt:
                heat_rr = np.mean(self.risk_surface[i, 0:4])  # lag 0-3
                self.cumulative_rr[f'heat_{temp_center}'] = heat_rr

            # 冷窗诊断覆盖全部有效日历槽。
            elif temp_center < self.mmt:
                cold_rr = np.mean(self.risk_surface[i, :self.max_lag_cold + 1])
                self.cumulative_rr[f'cold_{temp_center}'] = cold_rr

        # 存储温度-RR映射 (结合文献先验平滑)
        for i in range(len(temp_bins) - 1):
            temp_center = (temp_bins[i] + temp_bins[i+1]) / 2
            # 上面的跨日均值只作诊断。实际映射取当日列，避免后续再按历史温度加权两次。
            local_rr = self.risk_surface[i, 0]
            # 分箱中心不能四舍五入到整数，否则窄温区的样本数会互相覆盖。
            sample_count = self.sample_counts[float(temp_center)]

            # 获取文献RR先验
            lit_rr = self._get_literature_rr(temp_center)

            # 动态权重: 样本量越小，越依赖文献
            # 至少30天数据才能完全信任本地估计
            data_confidence = min(sample_count / 30.0, 1.0)
            dynamic_weight = self.literature_weight + (1 - self.literature_weight) * (1 - data_confidence)

            # 混合估计
            blended_rr = (1 - dynamic_weight) * local_rr + dynamic_weight * lit_rr

            # 应用RR上限
            blended_rr = min(blended_rr, self.rr_cap_single)

            self.temperature_rr[float(temp_center)] = blended_rr

    def _get_literature_rr(self, temperature):
        """根据温度获取文献RR先验值"""
        mmt = self.mmt if self.mmt else 23.0

        if temperature >= mmt:
            # 热效应 - 基于文献分位数RR
            heat_priors = self.literature_priors['heat_rr']
            p75 = self.percentiles.get('p75', 25)
            p90 = self.percentiles.get('p90', 30)
            p95 = self.percentiles.get('p95', 33)
            p99 = self.percentiles.get('p99', 36)

            if temperature >= p99:
                return heat_priors['p99']['typical']
            elif temperature >= p95:
                return heat_priors['p95']['typical']
            elif temperature >= p90:
                return heat_priors['p90']['typical']
            elif temperature >= p75:
                return heat_priors['p75']['typical']
            else:
                # MMT到p75之间，线性插值
                return 1.0 + (heat_priors['p75']['typical'] - 1.0) * (temperature - mmt) / max(p75 - mmt, 1)
        else:
            # 冷效应 - 基于文献分位数RR
            cold_priors = self.literature_priors['cold_rr']
            p1 = self.percentiles.get('p1', 0)
            p5 = self.percentiles.get('p5', 3)
            p10 = self.percentiles.get('p10', 6)
            p25 = self.percentiles.get('p25', 12)

            if temperature <= p1:
                return cold_priors['p1']['typical']
            elif temperature <= p5:
                # p1到p5之间插值
                ratio = (p5 - temperature) / max(p5 - p1, 1)
                return cold_priors['p5']['typical'] + ratio * (cold_priors['p1']['typical'] - cold_priors['p5']['typical'])
            elif temperature <= p10:
                ratio = (p10 - temperature) / max(p10 - p5, 1)
                return cold_priors['p10']['typical'] + ratio * (cold_priors['p5']['typical'] - cold_priors['p10']['typical'])
            elif temperature <= p25:
                ratio = (p25 - temperature) / max(p25 - p10, 1)
                return cold_priors['p25']['typical'] + ratio * (cold_priors['p10']['typical'] - cold_priors['p25']['typical'])
            else:
                # p25到MMT之间，线性下降到1.0
                return 1.0 + (cold_priors['p25']['typical'] - 1.0) * (mmt - temperature) / max(mmt - p25, 1)

    def _calculate_lag_weights(self, merged_df):
        """使用文献标准化滞后权重（保持全序列归一化总和为 1.0，禁止截断至 0.63）。"""
        heat_weights = list(self.literature_priors['lag_weights']['heat'][:self.max_lag + 1])
        heat_sum = sum(heat_weights) or 1.0
        self.lag_weights['heat'] = {i: float(w) / heat_sum for i, w in enumerate(heat_weights)}

        cold_weights = list(self.literature_priors['lag_weights']['cold'][:self.max_lag_cold + 1])
        cold_sum = sum(cold_weights) or 1.0
        self.lag_weights['cold'] = {i: float(w) / cold_sum for i, w in enumerate(cold_weights)}

    def _set_literature_disease_rr(self):
        """使用纯文献参数设置病种RR"""
        lit_disease = self.literature_priors['disease_rr']

        self.disease_specific_rr['respiratory'] = {
            'name': '呼吸系统疾病',
            'cold_sensitivity': lit_disease['respiratory']['cold_sensitivity'],
            'heat_sensitivity': lit_disease['respiratory']['heat_sensitivity'],
            'lag_profile': 'cold',
            'age_modifier': self._create_age_modifier('cold')
        }
        self.disease_specific_rr['cardiovascular'] = {
            'name': '心脑血管疾病',
            'cold_sensitivity': lit_disease['cardiovascular']['cold_sensitivity'],
            'heat_sensitivity': lit_disease['cardiovascular']['heat_sensitivity'],
            'hot_night_sensitivity': lit_disease['cardiovascular']['hot_night_sensitivity'],
            'lag_profile': 'heat',
            'age_modifier': self._create_age_modifier('heat')
        }
        self.disease_specific_rr['digestive'] = {
            'name': '消化系统疾病',
            'cold_sensitivity': lit_disease['digestive']['cold_sensitivity'],
            'heat_sensitivity': lit_disease['digestive']['heat_sensitivity'],
            'lag_profile': 'heat',
            'age_modifier': self._create_age_modifier('heat')
        }

    def _create_age_modifier(self, effect_type):
        """创建基于文献的年龄修正函数

        参数:
        - effect_type: 'cold' 或 'heat'
        """
        lit_age = self.literature_priors['age_modifiers']

        def modifier(age):
            try:
                age = int(age)
                if age >= 75:
                    return lit_age['75+'][effect_type]
                elif age >= 60:
                    return lit_age['60-74'][effect_type]
                else:
                    return 1.0
            except (TypeError, ValueError):
                return 1.0

        return modifier

    def _calculate_seasonal_baseline(self, merged_df):
        """计算季节基线"""
        # 按月份计算平均门诊量
        monthly_avg = merged_df.groupby('month')['visits'].mean()
        overall_avg = merged_df['visits'].mean()

        # 未覆盖月份保持缺失，不能用全年均值伪造本月基线。
        self.seasonal_baseline = {
            int(month): {'avg_visits': float(avg), 'seasonal_factor': float(avg / overall_avg)}
            for month, avg in monthly_avg.items()
        }

    def _get_base_rr_bounds(self, temperature):
        """从已加载的外部校准曲线中插值获取 95% 置信区间 [rr_low, rr_high]。"""
        if not getattr(self, 'profile_loaded', False):
            return None, None
        temp_grid = getattr(self, '_profile_temp_grid', None)
        low_grid = getattr(self, '_profile_rr_low_grid', None)
        high_grid = getattr(self, '_profile_rr_high_grid', None)
        if temp_grid is None or low_grid is None or high_grid is None:
            return None, None
        t_val = float(temperature)
        rr_low = float(np.interp(t_val, temp_grid, low_grid, left=low_grid[0], right=low_grid[-1]))
        rr_high = float(np.interp(t_val, temp_grid, high_grid, left=high_grid[0], right=high_grid[-1]))
        return max(0.01, rr_low), max(0.01, rr_high)

    def _unavailable(self, reason, temperature=None):
        """未训练、当日输入无效或超出曲线时不输出中性 RR。"""
        grid = getattr(self, '_profile_temp_grid', None)
        return None, {
            'status': 'unavailable',
            'reason': reason,
            'calculation_branch': 'unavailable',
            'temperature': temperature,
            'profile_range_c': [float(grid[0]), float(grid[-1])] if grid is not None else None,
            'raw_dlnm_rr': None,
            'dlnm_adjusted_rr': None,
            'final_rr': None,
            'rr_low': None,
            'rr_high': None,
            'lag_weighting_applied': False,
            'lag_used_indices': [],
        }

    def calculate_reference_rr(self, temperature):
        """显式调用旧版简式，限离线方法对照。常规推断不走此路径。"""
        temperature = parse_dlnm_temperature(temperature)
        if temperature is None:
            return self._unavailable('invalid_temperature')
        deviation = abs(temperature - 20)
        rr = 1.0 + 0.015 * deviation
        return rr, {
            'status': 'research_only',
            'calculation_branch': 'untrained_fallback',
            'base_rr': rr,
            'raw_dlnm_rr': rr,
            'rr_low': None,
            'rr_high': None,
            'adjusted_rr_low': None,
            'adjusted_rr_high': None,
            'disease_modifier': 1.0,
            'dlnm_disease_modifier': 1.0,
            'age_modifier': 1.0,
            'dlnm_age_modifier': 1.0,
            'uncapped_final_rr': rr,
            'dlnm_adjusted_rr': rr,
            'rr_cap': None,
            'rr_cap_applied': False,
            'final_rr': rr,
            'mmt_boundary_flag': None,
            'outcome_scope': 'untrained',
            'is_cases_60plus_aligned': False,
            'outcome_lineage': {},
            'lag_weighting_applied': False,
            'lag_mode': 'untrained_fallback',
            'temperature': temperature,
            'deviation_from_reference': deviation,
        }

    def calculate_rr(self, temperature, lag_temperatures=None, disease_type=None, age=None):
        """返回温度相对风险及其口径。缺依据时返回 None 和原因码。

        lag_temperatures 从 lag0（当日）开始往前，缺日必须保留原位。
        """
        temperature = parse_dlnm_temperature(temperature)
        if temperature is None:
            return self._unavailable('invalid_temperature')
        if not self.model_trained:
            return self._unavailable('model_unavailable', temperature)
        grid = getattr(self, '_profile_temp_grid', None)
        if grid is not None and not grid[0] <= temperature <= grid[-1]:
            return self._unavailable('outside_profile_range', temperature)

        mmt = self.mmt if self.mmt is not None else 20.0
        profile_loaded = bool(getattr(self, 'profile_loaded', False))
        curve_is_cumulative = bool(getattr(self, 'curve_is_cumulative', profile_loaded))

        # 基础/累积 RR 计算
        rr = self._get_base_rr(temperature)
        rr_low, rr_high = self._get_base_rr_bounds(temperature)

        # 按自然日保留空位，先限定热/冷窗口再清理，窗外读数不能填补窗内缺日。
        window = getattr(self, 'max_lag', 7) if temperature >= mmt else getattr(self, 'max_lag_cold', 14)
        if lag_temperatures is None:
            lag_temperatures = ()
        if not isinstance(lag_temperatures, (list, tuple, np.ndarray, pd.Series)):
            return self._unavailable('invalid_lag_series', temperature)
        if isinstance(lag_temperatures, np.ndarray) and lag_temperatures.ndim != 1:
            return self._unavailable('invalid_lag_series', temperature)
        lag_window = [parse_dlnm_temperature(item) for item in islice(lag_temperatures, window + 1)]
        if grid is not None and not curve_is_cumulative:
            lag_window = [
                t if t is not None and grid[0] <= t <= grid[-1] else None for t in lag_window
            ]
        missing_lag_days = lag_window.count(None)

        # 已累积曲线不再逐日加权。当天只用主参数，序列的第 0 位不重复计入。
        used_indices = []
        if curve_is_cumulative:
            lag_mode = 'cumulative_allRRfit_no_reweight'
        else:
            lag_mode = 'single_day_base_rr'
            if any(value is not None for value in lag_window[1:]):
                rr, used_indices = self._apply_lag_effects(
                    temperature, lag_window, rr, include_indices=True
                )
                if any(index > 0 for index in used_indices):
                    lag_mode = 'normalized_lag_weights'
        lag_weighting_applied = lag_mode == 'normalized_lag_weights'
        if lag_weighting_applied:
            # 只有单点区间，没有跨日协方差，不能把当日区间当成加权结果的区间。
            rr_low = rr_high = None

        # 病种专项调整
        disease_modifier = 1.0
        if disease_type and disease_type in self.disease_specific_rr:
            disease_info = self.disease_specific_rr[disease_type]
            if temperature < mmt:
                disease_modifier = disease_info.get('cold_sensitivity', 1.0)
            else:
                disease_modifier = disease_info.get('heat_sensitivity', 1.0)

        # 年龄修正 (使用文献参数)
        age_modifier = 1.0
        if age is not None:
            try:
                age = int(age)
                effect_type = 'cold' if temperature < mmt else 'heat'
                if disease_type and disease_type in self.disease_specific_rr:
                    age_mod_func = self.disease_specific_rr[disease_type].get('age_modifier')
                    if callable(age_mod_func):
                        age_modifier = age_mod_func(age)
                else:
                    lit_age = self.literature_priors['age_modifiers']
                    if age >= 75:
                        age_modifier = lit_age['75+'][effect_type]
                    elif age >= 60:
                        age_modifier = lit_age['60-74'][effect_type]
                    else:
                        age_modifier = 1.0
            except (TypeError, ValueError):
                pass

        uncapped_final_rr = rr * disease_modifier * age_modifier
        final_rr = min(uncapped_final_rr, self.rr_cap_cumulative)
        adjusted_rr_low = (
            min(rr_low * disease_modifier * age_modifier, self.rr_cap_cumulative)
            if rr_low is not None
            else None
        )
        adjusted_rr_high = (
            min(rr_high * disease_modifier * age_modifier, self.rr_cap_cumulative)
            if rr_high is not None
            else None
        )

        return final_rr, {
            'status': 'ok',
            'base_rr': rr,
            'raw_dlnm_rr': rr,
            'rr_low': rr_low,
            'rr_high': rr_high,
            'adjusted_rr_low': adjusted_rr_low,
            'adjusted_rr_high': adjusted_rr_high,
            'disease_modifier': disease_modifier,
            'dlnm_disease_modifier': disease_modifier,
            'age_modifier': age_modifier,
            'dlnm_age_modifier': age_modifier,
            'uncapped_final_rr': uncapped_final_rr,
            'dlnm_adjusted_rr': final_rr,
            'rr_cap': self.rr_cap_cumulative,
            'final_rr': final_rr,
            'mmt': mmt,
            'mmt_boundary_flag': getattr(self, 'mmt_boundary_flag', False),
            'outcome_scope': getattr(self, 'outcome_scope', 'unknown'),
            'is_cases_60plus_aligned': bool(getattr(self, 'is_cases_60plus_aligned', False)),
            'outcome_lineage': dict(getattr(self, 'outcome_lineage', {}) or {}),
            'lag_weighting_applied': lag_weighting_applied,
            'lag_mode': lag_mode,
            'lag_valid_days': len(lag_window) - missing_lag_days,
            'lag_outside_window_days': len(lag_temperatures) - len(lag_window),
            'lag_used_indices': used_indices,
            'lag_missing_days': missing_lag_days,
            'temperature': temperature,
            'deviation_from_mmt': abs(temperature - mmt),
            'literature_weight': self.literature_weight,
            'calculation_branch': 'trained_model',
            'rr_cap_applied': uncapped_final_rr > self.rr_cap_cumulative,
        }

    def _get_base_rr(self, temperature):
        """获取基础相对风险 (整合文献先验)"""
        if getattr(self, 'profile_loaded', False) and self._profile_temp_grid is not None and self._profile_rr_grid is not None:
            rr = float(np.interp(
                float(temperature),
                self._profile_temp_grid,
                self._profile_rr_grid,
                left=self._profile_rr_grid[0],
                right=self._profile_rr_grid[-1]
            ))
            return min(max(rr, 0.01), self.rr_cap_single)

        # 确保有MMT
        mmt = self.mmt if self.mmt is not None else 23.0

        # 从temperature_rr映射中查找最近的温度
        if not self.temperature_rr:
            # 使用文献先验
            rr = self._get_literature_rr(temperature)
            return min(rr, self.rr_cap_single)

        try:
            # 找到最近的温度对应的RR
            nearest_temp = min(self.temperature_rr.keys(), key=lambda x: abs(x - temperature))
            local_rr = float(self.temperature_rr[nearest_temp])

            # 如果温度距离最近点超过2度，使用文献值插值
            if abs(temperature - nearest_temp) > 2:
                lit_rr = self._get_literature_rr(temperature)
                # 距离越远，越依赖文献
                distance_weight = min(abs(temperature - nearest_temp) / 5.0, 1.0)
                rr = (1 - distance_weight) * local_rr + distance_weight * lit_rr
            else:
                rr = local_rr

            # 应用RR上限
            return min(rr, self.rr_cap_single)

        except (ValueError, TypeError):
            # 如果出错，使用文献先验
            rr = self._get_literature_rr(temperature)
            return min(rr, self.rr_cap_single)

    def _apply_lag_effects(self, current_temp, lag_temps, base_rr, *, include_indices=False):
        """非累积曲线仅用原滞后日对应的正权重，按实际可用权重和归一。"""
        mmt = self.mmt if self.mmt is not None else 20.0
        side = 'heat' if current_temp >= mmt else 'cold'
        weights = getattr(self, 'lag_weights', {}).get(side)
        if not weights:
            weights = dict(enumerate(self.literature_priors['lag_weights'][side]))
        window = getattr(self, 'max_lag', 7) if side == 'heat' else getattr(self, 'max_lag_cold', 14)

        terms = []
        for lag in range(min(len(lag_temps), window + 1)):
            if lag > 0 and lag_temps[lag] is None:
                continue
            # 未配置的滞后日不补造默认权重。
            weight = float(weights.get(lag, 0))
            if not math.isfinite(weight) or weight < 0:
                raise ValueError("滞后权重必须为非负有限数")
            if weight > 0:
                value = base_rr if lag == 0 else self._get_base_rr(lag_temps[lag])
                terms.append((lag, weight, float(value)))
        if not terms:
            raise ValueError("窗口内没有有效的滞后权重")
        total_weight = math.fsum(weight for _, weight, _ in terms)
        rr = math.fsum(weight * value for _, weight, value in terms) / total_weight
        if include_indices:
            return rr, [index for index, _, _ in terms]
        return rr

    def calculate_attributable_fraction(self, temperature, baseline_temp=None):
        """
        计算可归因分数 (Attributable Fraction)
        AF = (RR - 1) / RR
        """
        if baseline_temp is None:
            baseline_temp = self.mmt

        rr_t, details = self.calculate_rr(temperature)
        rr_b, baseline = self.calculate_rr(baseline_temp)
        if rr_t is None or rr_b is None:
            return {
                'status': 'unavailable', 'af': None, 'rr': None,
                'reason': details.get('reason') or baseline.get('reason'),
                'interpretation': '缺少可比较的模型结果',
            }
        rr = rr_t / rr_b
        af = (rr - 1) / rr if rr > 1 else 0
        return {
            'status': 'ok',
            'af': af,
            'rr': rr,
            'interpretation': f'两处曲线值之比为 {rr:.3f}，仅供模型对照。',
        }

    def get_risk_thresholds(self):
        """获取风险阈值"""
        return {
            'heat_extreme': self.percentiles.get('p95', 35),
            'heat_warning': self.percentiles.get('p90', 32),
            'cold_warning': self.percentiles.get('p10', 5),
            'cold_extreme': self.percentiles.get('p5', 2),
            'mmt': self.mmt,
            'hot_night_threshold': self.tmin_p90 if self.tmin_p90 is not None else 22,
            'temperature_threshold_source': 'offline_daily_data' if self.percentiles else 'fixed_reference',
            'night_threshold_source': 'offline_daily_data' if self.tmin_p90 is not None else 'fixed_reference',
        }

    def identify_extreme_weather_events(self, temperature, duration=1, is_night_temp=False):
        """
        识别极端天气事件

        参数:
        - temperature: 温度
        - duration: 持续天数
        - is_night_temp: 是否为夜间最低温度

        返回:
        - event_type: 事件类型
        - severity: 严重程度
        """
        thresholds = self.get_risk_thresholds()
        events = []

        # 热浪检测
        if temperature >= thresholds['heat_extreme']:
            if duration >= 3:
                events.append({
                    'type': '热浪',
                    'severity': 'extreme',
                    'description': f'连续{duration}天极端高温(>{thresholds["heat_extreme"]:.1f}°C)',
                    'rr_multiplier': 1.5 + 0.1 * (duration - 3)
                })
            else:
                events.append({
                    'type': '高温',
                    'severity': 'high',
                    'description': f'极端高温({temperature:.1f}°C)',
                    'rr_multiplier': 1.3
                })
        elif temperature >= thresholds['heat_warning']:
            events.append({
                'type': '高温预警',
                'severity': 'medium',
                'description': f'高温({temperature:.1f}°C)',
                'rr_multiplier': 1.15
            })

        # 寒潮检测
        if temperature <= thresholds['cold_extreme']:
            if duration >= 3:
                events.append({
                    'type': '寒潮',
                    'severity': 'extreme',
                    'description': f'连续{duration}天极端低温(<{thresholds["cold_extreme"]:.1f}°C)',
                    'rr_multiplier': 1.4 + 0.08 * (duration - 3)
                })
            else:
                events.append({
                    'type': '低温',
                    'severity': 'high',
                    'description': f'极端低温({temperature:.1f}°C)',
                    'rr_multiplier': 1.25
                })
        elif temperature <= thresholds['cold_warning']:
            events.append({
                'type': '低温预警',
                'severity': 'medium',
                'description': f'低温({temperature:.1f}°C)',
                'rr_multiplier': 1.12
            })

        # 热夜检测
        if is_night_temp and temperature >= thresholds.get('hot_night_threshold', 22):
            events.append({
                'type': '热夜',
                'severity': 'medium',
                'description': f'夜间最低温度过高({temperature:.1f}°C)',
                'rr_multiplier': 1.2,
                'cardiovascular_risk': 'elevated'
            })

        return events

    def get_model_summary(self):
        """获取模型摘要"""
        if not self.model_trained:
            return {'status': '模型未训练'}

        return {
            'status': '模型已训练',
            'model_source': self.model_source,
            'profile_loaded': self.profile_loaded,
            'profile_name': self.profile_name,
            'profile_range_c': ([float(self._profile_temp_grid[0]), float(self._profile_temp_grid[-1])]
                                if self._profile_temp_grid is not None else None),
            'profile_metrics': self.model_profile_metrics,
            'curve_is_cumulative': bool(getattr(self, 'curve_is_cumulative', False)),
            'has_confidence_interval': bool(
                getattr(self, '_profile_rr_low_grid', None) is not None
                and getattr(self, '_profile_rr_high_grid', None) is not None
            ),
            'mmt': self.mmt,
            'mmt_boundary_flag': bool(getattr(self, 'mmt_boundary_flag', False)),
            'outcome_scope': getattr(self, 'outcome_scope', 'unknown'),
            'baseline_outcome_scope': getattr(self, 'baseline_outcome_scope', 'unavailable'),
            'is_cases_60plus_aligned': bool(getattr(self, 'is_cases_60plus_aligned', False)),
            'outcome_lineage': dict(getattr(self, 'outcome_lineage', {}) or {}),
            'local_mmt': getattr(self, '_local_mmt', None),
            'literature_mmt': self.literature_priors['mmt']['typical'],
            'literature_weight': self.literature_weight,
            'percentiles': self.percentiles,
            'max_lag': self.max_lag,
            'max_lag_cold': self.max_lag_cold,
            'rr_caps': {
                'single_day': self.rr_cap_single,
                'cumulative': self.rr_cap_cumulative
            },
            'sample_counts': self.sample_counts,
            'disease_specific_models': list(self.disease_specific_rr.keys()),
            'risk_thresholds': self.get_risk_thresholds(),
            'seasonal_factors': {
                month: data['seasonal_factor']
                for month, data in self.seasonal_baseline.items()
            },
            'calibration_sources': [
                'Zeng2016_IJERPH (MMT by region)',
                'Huang2015_BMJOpen (age modifiers)',
                'Yang2012_Guangzhou (cause-specific RR)',
                'Wu2025_PMC (hot nights)',
                'Zhao2019_EnvHealth (respiratory outpatient)'
            ]
        }


# 单例实例
_dlnm_service = None

def get_dlnm_service():
    """获取DLNM服务单例"""
    global _dlnm_service
    if _dlnm_service is None:
        _dlnm_service = DLNMRiskService()
    return _dlnm_service


# 测试代码
if __name__ == '__main__':
    print("=" * 60)
    print("DLNM风险函数模型测试 (文献校准版)")
    print("=" * 60)

    # 测试不同文献权重
    for lit_weight in [0.0, 0.5, 1.0]:
        print(f"\n{'='*60}")
        print(f"文献权重 = {lit_weight}")
        print("=" * 60)

        service = DLNMRiskService(literature_weight=lit_weight)

        print("\n模型摘要:")
        summary = service.get_model_summary()
        if not service.model_trained:
            print("未加载有效模型，跳过曲线对照")
            continue
        print(f"  MMT: {summary['mmt']:.1f}°C (本地: {summary.get('local_mmt', 'N/A')}, 文献: {summary['literature_mmt']})")
        print(f"  RR上限: 单日={summary['rr_caps']['single_day']}, 累积={summary['rr_caps']['cumulative']}")

        print("\n风险计算测试 (各温度RR):")
        for temp in [0, 5, 8, 10, 15, 20, 25, 30, 35]:
            rr, breakdown = service.calculate_rr(temp)
            if rr is None:
                print(f"  温度 {temp:3d}°C: 暂无曲线值（{breakdown['reason']}）")
                continue
            cap_flag = " [CAP]" if breakdown.get('rr_cap_applied') else ""
            print(f"  温度 {temp:3d}°C: RR = {rr:.3f}{cap_flag}")

        print("\n年龄分层RR (8°C, 冷效应):")
        for age in [40, 65, 80]:
            rr, breakdown = service.calculate_rr(8, age=age)
            print(f"  年龄 {age}岁: RR = {rr:.3f} (年龄修正 x{breakdown['age_modifier']:.2f})")

        print("\n病种分层RR (8°C):")
        for disease in ['respiratory', 'cardiovascular', 'digestive']:
            rr, breakdown = service.calculate_rr(8, disease_type=disease)
            name = service.disease_specific_rr.get(disease, {}).get('name', disease)
            print(f"  {name}: RR = {rr:.3f} (病种修正 x{breakdown['disease_modifier']:.2f})")

    print("\n" + "=" * 60)
    print("推荐使用: literature_weight=0.5 (平衡本地数据与文献先验)")
    print("=" * 60)


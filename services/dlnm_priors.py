"""DLNM 文献先验参数与温度相对风险曲线。"""

DEFAULT_MMT = 23.0

# ============================================================
# 文献参数 - 基于中国南方亚热带地区多中心研究
# 主要来源: Zeng2016, Huang2015, Yang2012, Wu2025, Zhao2019
# ============================================================
LITERATURE_PRIORS: dict[str, dict] = {
    # MMT先验 (江西都昌县，中部亚热带)
    'mmt': {
        'range': (20.0, 26.0),  # 可接受范围
        'typical': DEFAULT_MMT,  # 典型值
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


def literature_rr(
    temperature: float,
    mmt: float | None,
    percentiles: dict[str, float],
    priors: dict[str, dict],
) -> float:
    """根据温度获取文献RR先验值"""
    mmt = mmt if mmt else DEFAULT_MMT

    if temperature >= mmt:
        # 热效应 - 基于文献分位数RR
        heat_priors = priors['heat_rr']
        p75 = percentiles.get('p75', 25)
        p90 = percentiles.get('p90', 30)
        p95 = percentiles.get('p95', 33)
        p99 = percentiles.get('p99', 36)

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
        cold_priors = priors['cold_rr']
        p1 = percentiles.get('p1', 0)
        p5 = percentiles.get('p5', 3)
        p10 = percentiles.get('p10', 6)
        p25 = percentiles.get('p25', 12)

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

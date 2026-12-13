"""都昌两张历史比较图使用的纯计算函数。输入的来源和版本由读取层验证。"""
from __future__ import annotations

import math

ANCHORS = {
    "day": [29., 39.], "night": [23., 27.], "share": [5., 26.],
    "built": [0., 50.], "tree": [0., 100.], "amount": [0., 511.],
}
AXES = ("hvi_intensity", "risk_burden")
FEATURES = ("day", "night", "built", "tree", "population")
WEIGHTS = (0.2, 0.2, 0.1, 0.1, 0.4)

def _in_range(value, low, high):
    # 先比较范围，避免把布尔值、数值字符串或超大整数当作有效观测。
    return type(value) in (float, int) and low <= value <= high


def status(p):
    support = p.get("positive_population_support")
    water = p.get("permanent_water_pct")
    if type(support) is not bool or not _in_range(water, 0, 100):
        return "incomplete"
    if not support:
        return "no_population"
    return "water_review" if water >= 50 else "eligible"


def fraction(v, key):
    low, high = ANCHORS[key]
    if not _in_range(v, -100, 100) or (key in ("share", "tree", "built") and v < 0):
        raise ValueError("温度或百分比无效")
    return max(0., min(1., (v - low) / (high - low)))


def amount_band(n):
    """仅使用同格内 65 岁及以上人口模型量。不要用全龄人数、面积或建成比例补齐。"""
    if not _in_range(n, 0, 1e9):
        raise ValueError("人口模型量无效")
    return min(20, math.floor(20 * math.log1p(n) / math.log1p(ANCHORS["amount"][1]) + .5))


def components(cell, night, band):
    """依次返回白天、夜间、建成、反向树木、年龄占比和老年人口量档的固定刻度。"""
    if status(cell) != "eligible" or type(band) is not int or not 0 <= band <= 20:
        raise ValueError("不可比网格或无效人口分档")
    return (fraction(cell.get("q3_lst_c_mean"), "day"), fraction(night, "night"),
            fraction(cell.get("built_up_pct"), "built"), 1 - fraction(cell.get("tree_cover_pct"), "tree"),
            fraction(cell.get("age65_share_pct"), "share"), band / 20)


def weighted_score(components, omit=None):
    """支持单格或列向量。留一法只剔除明确指定的一项，其余权重重新归一。"""
    if omit is not None and omit not in FEATURES:
        raise ValueError("未知的留一指标")
    pairs = [(v, w) for v, w, name in zip(components, WEIGHTS, FEATURES, strict=True) if name != omit]
    return 100 * sum(v * w for v, w in pairs) / sum(w for _, w in pairs)

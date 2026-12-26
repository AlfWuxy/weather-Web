"""不依赖业务模型与应用上下文的成对样本统计。"""
from collections.abc import Sequence
import math


def pearson_corr(x_values: Sequence[float], y_values: Sequence[float]) -> float | None:
    """计算皮尔逊相关系数"""
    if not x_values or not y_values or len(x_values) != len(y_values) or len(x_values) < 2:
        return None
    x_mean = sum(x_values) / len(x_values)
    y_mean = sum(y_values) / len(y_values)
    num = sum((x - x_mean) * (y - y_mean) for x, y in zip(x_values, y_values))
    den_x = math.sqrt(sum((x - x_mean) ** 2 for x in x_values))
    den_y = math.sqrt(sum((y - y_mean) ** 2 for y in y_values))
    if den_x == 0 or den_y == 0:
        return None
    return num / (den_x * den_y)

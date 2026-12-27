"""社区综合风险指数的分档边界、名称和颜色。"""

COMMUNITY_LEVEL_NOTE = '等级按舍入前的综合风险指数确定，页面分值保留一位小数。'

# 下界含本数；最后一档包含 100。
_LEVELS = (
    (0, '最小', '#16a34a'),
    (20, '轻微', '#84cc16'),
    (40, '中等', '#f59e0b'),
    (60, '高', '#dc2626'),
    (80, '极高', '#7f1d1d'),
)


def community_level_from_index(risk_index: float) -> tuple[int, str, str]:
    """按计算值而非页面显示精度分档，保留原有的低端兜底。"""
    level = 0
    for candidate in range(len(_LEVELS) - 1, 0, -1):
        if risk_index >= _LEVELS[candidate][0]:
            level = candidate
            break
    _, name, color = _LEVELS[level]
    return level, name, color


def community_level_legend() -> list[dict]:
    """由同一组边界生成连续区间，空结果也有完整的五档说明。"""
    legend = []
    for level, (lower, name, color) in enumerate(_LEVELS):
        if level + 1 < len(_LEVELS):
            interval = f'{lower} ≤ 指数 < {_LEVELS[level + 1][0]}'
        else:
            interval = f'{lower} ≤ 指数 ≤ 100'
        legend.append({
            'level': level,
            'name': name,
            'color': color,
            'description': f'{interval}：项目综合风险等级 {level}（{name}）',
        })
    return legend

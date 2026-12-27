"""网页、小程序和每日同步共用的高温风险等级。"""

HEAT_RISK_LABELS = {
    'low': '低风险',
    'medium': '中风险',
    'high': '高风险',
    'extreme': '极高',
}


_HEAT_RANK = {label: rank for rank, label in enumerate(HEAT_RISK_LABELS.values(), start=1)}


def heat_risk_rank(label):
    """趋势图缺失日期保留空值，不能绘制为比低风险更低的零点。"""
    return _HEAT_RANK.get(label) if isinstance(label, str) else None


def heat_risk_label(result):
    """只接受计算服务定义的四种等级，缺测、非法类型和未知值均不推定为低风险。"""
    level = result.get('risk_level') if isinstance(result, dict) else None
    return HEAT_RISK_LABELS.get(level) if isinstance(level, str) else None

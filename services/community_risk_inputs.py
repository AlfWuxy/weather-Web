"""社区风险地图与缓存键共用的输入口径。"""
DEFAULT_WINDOW_DAYS = 30


def clamp_window_days(value):
    """日窗先转整数再限制到 7 至 120 天；缺失、非法值由入口处理。"""
    return max(7, min(int(value), 120))


def normalize_disease_filter(value):
    value = (value or '').strip()
    return '' if value in ('', 'all', '全部') else value

"""长者页只收固定选项。历史自由文本不转为行动编号。"""

DEBRIEF_OPTIONS = {
    'question_1': ('完成', '部分完成', '未完成'),
    'question_2': ('家人', '邻里', '社区服务', '无'),
    'question_3': ('需要', '不需要', '不确定'),
    'difficulty': ('天气不便', '往返不便', '用品不足', '时间冲突', '没有人手', '看不懂提示', '暂无困难'),
}

ACTION_CODES = frozenset({
    'air_check', 'avoid_sun', 'check_in', 'cold_bp_meds', 'cold_indoor_warmth',
    'cold_morning_peak', 'contact_now', 'cooling', 'cooling_center', 'hydrate',
    'shade', 'stay_cool', 'stay_indoor', 'ventilate', 'watch_signs', 'water', 'wind_check',
})


def debrief_answers(form):
    """空选项按缺失处理。任何异常值或撞名多选使整份复盘无效。"""
    fields = set(DEBRIEF_OPTIONS) | {'short_code', 'token', 'csrf_token', 'debrief_optin'}
    if (set(form) - fields or any(len(form.getlist(k)) != 1 for k in form)
            or form.get('debrief_optin') not in {None, '', '1'}):
        return None
    result = {}
    for field, allowed in DEBRIEF_OPTIONS.items():
        value = form.get(field, '')
        if value and value not in allowed:
            return None
        result[field] = value or None
    return result if any(result.values()) else None


def selected_code(form, payload):
    """未决定单独编码，非法值不可悄悄并入该选项。"""
    if len(form.getlist('action_id')) > 1:
        return None
    raw = form.get('action_id', payload.get('action_id', 'undecided'))
    if isinstance(raw, str) and (raw in ACTION_CODES or raw == 'undecided'):
        return raw
    return None

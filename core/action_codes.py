"""确认和求助页只接收固定选项。旧记录不改写，也不回显自由文本。"""

DEBRIEF_QUESTIONS = (
    ('question_1', '今天做得怎么样？', ('完成', '部分完成', '未完成')),
    ('question_2', '主要是谁帮了你？', ('家人', '邻里', '社区服务', '无')),
    ('question_3', '还需要更多帮忙吗？', ('需要', '不需要', '不确定')),
    ('difficulty', '今天遇到了什么困难？', (
        '天气不便', '往返不便', '用品不足', '时间冲突', '没有人手', '看不懂提示', '暂无困难',
    )),
)
DEBRIEF_OPTIONS = {name: options for name, _, options in DEBRIEF_QUESTIONS}
HELP_NOTE_OPTIONS = ('请给我回电话', '请来看看我', '请帮我联系家人')


def checked_answers(values):
    """允许跳过单题。只要有一题不是固定选项，就拒绝整份记录。"""
    answers = {}
    for name, options in DEBRIEF_OPTIONS.items():
        value = values.get(name)
        if value is not None and value != '' and value not in options:
            return None
        answers[name] = value or None
    return answers if any(answers.values()) else None


def debrief_answers(form, files):
    """只接受单值表单，兼容旧页面显式提交的未勾选值。"""
    allowed = DEBRIEF_OPTIONS.keys() | {'short_code', 'token', 'csrf_token', 'debrief_optin'}
    if (files or set(form) - allowed
            or any(len(form.getlist(key)) != 1 for key in form)
            or form.get('debrief_optin') not in (None, '', '0', '1')):
        return None
    return checked_answers(form)


def visible_debrief(debrief, status):
    """调用方先校验家属身份，再核对当天、对应关系、展示授权和答案。"""
    if (debrief is None or status is None or status.debrief_optin is not True
            or not debrief.pair_id or debrief.pair_id != status.pair_id
            or not debrief.date or debrief.date != status.status_date):
        return None
    return checked_answers({name: getattr(debrief, name, None) for name in DEBRIEF_OPTIONS})

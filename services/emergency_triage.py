# -*- coding: utf-8 -*-
"""
紧急分流模块（关键词匹配）
"""
import os
import re

from core.time_utils import utcnow


DEFAULT_KEYWORDS = [
    '胸痛', '胸闷', '呼吸困难', '气喘不上来', '意识模糊', '说话不清', '口齿不清',
    '严重头晕', '持续头晕', '单侧无力', '一侧无力', '肢体无力', '面部歪斜',
    '突然昏倒', '昏迷', '抽搐', '剧烈腹痛', '大出血', '呕血',
    # 热射病与重度中暑
    '热射病', '重度中暑', '高热无汗', '神志不清', '叫不醒', '胡言乱语', '晕厥', '休克',
    # 脑卒中（FAST）与神经系统红旗
    '口角歪斜', '半身不遂', '偏瘫', '吞咽困难',
    # 急性心肺与消化道出血
    '心绞痛', '胸口压榨', '喘不过气', '呼吸急促', '嘴唇发紫', '紫绀', '咯血', '咳血', '便血', '黑便',
]

_CLAUSE_SPLIT_RE = re.compile(r'[，,。！？!?；;\n]+')
_PIVOT_RE = re.compile(r'(?:但是|不过|还是|但|却|仍|又)')
_NEGATION_RE = re.compile(r'(?:没有|并无|未见|未出现|并没|否认|排除|无|不|没|未)[^，,。！？!?；;\s]{0,4}$')


def _is_keyword_affirmed(text, kw):
    """按子句检查关键词是否至少存在一次未被否定词修饰的出现。"""
    for clause in _CLAUSE_SPLIT_RE.split(text):
        start = 0
        while True:
            pos = clause.find(kw, start)
            if pos == -1:
                break
            prefix = clause[max(0, pos - 8):pos]
            pivots = list(_PIVOT_RE.finditer(prefix))
            if pivots:
                prefix = prefix[pivots[-1].end():]
            if not _NEGATION_RE.search(prefix):
                return True
            start = pos + len(kw)
    return False


def triage_symptoms(text, keywords=None):
    """基于关键词的紧急分流判断"""
    if not text or not isinstance(text, str):
        return {
            'is_emergency': False,
            'actions': [],
            'matched_keywords': [],
            'triage_time': utcnow().isoformat(),
            'disclaimer': '系统提示仅供参考，不能替代医生诊断。'
        }

    keyword_list = keywords
    if keyword_list is None:
        env_keywords = os.getenv('EMERGENCY_TRIAGE_KEYWORDS')
        if env_keywords:
            keyword_list = [k.strip() for k in re.split(r'[，,;；\s]+', env_keywords) if k.strip()]
        else:
            keyword_list = DEFAULT_KEYWORDS
    matched = []
    for kw in keyword_list:
        if kw and kw in text and _is_keyword_affirmed(text, kw):
            matched.append(kw)

    is_emergency = bool(matched)
    actions = []
    if is_emergency:
        actions = [
            '如出现胸痛、呼吸困难或意识不清，请立即就医或拨打120。',
            '建议尽快联系家属或村医协助处理。'
        ]

    return {
        'is_emergency': is_emergency,
        'actions': actions,
        'matched_keywords': matched[:5],
        'triage_time': utcnow().isoformat(),
        'disclaimer': '系统提示仅供参考，不能替代医生诊断。'
    }

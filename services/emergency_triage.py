# -*- coding: utf-8 -*-
"""
不适分流。封闭选项与问答关键词分开处理。
"""
from collections.abc import Mapping
import os
import re

from core.time_utils import utcnow


def screening_safety_gate(screening):
    """症状优先于评分。即使漏答、重复提交，也不把明显不适当成无症状。

    这里只决定先显示哪条行动提示，不推断病情或代替呼救。
    参考 https://medlineplus.gov/ency/article/001927.htm
    本地急救电话见 https://www.gov.uk/foreign-travel-advice/china/health
    """
    if not isinstance(screening, Mapping):
        return None
    if hasattr(screening, 'getlist'):
        raw = screening.getlist('symptom_level')
    else:
        raw = screening.get('symptom_level')
        if not isinstance(raw, (list, tuple, set)):
            raw = [raw]
    values = {value.strip().lower() for value in raw if isinstance(value, str)}
    severe = 'severe' in values
    if not severe and 'moderate' not in values:
        return None
    return {
        'code': 'symptom_severe' if severe else 'symptom_moderate',
        'title': '明显不适，请先寻求医疗帮助' if severe else '身体不适，请先联系医生',
        'score_allowed': False,
        'actions': [
            '如有突发或持续胸痛、呼吸困难、意识模糊或昏倒等紧急情况，立即拨打 120。不要等网页结果或家人回复。',
            '请尽快就医，可请身边的人协助。网站没有代你呼救。',
        ],
    }


DEFAULT_KEYWORDS = [
    '热射病', '重度中暑', '中暑', '高热无汗', '高热',
    '少尿', '无尿', '严重脱水', '脱水',
    '剧烈胸痛', '胸痛', '胸闷', '呼吸困难', '气喘不上来',
    '意识模糊', '意识不清', '说话不清', '口齿不清',
    '严重头晕', '持续头晕', '单侧无力', '一侧无力', '肢体无力', '面部歪斜',
    '突然昏倒', '昏迷', '抽搐', '剧烈腹痛', '大出血', '呕血',
]


def triage_symptoms(text, keywords=None):
    """基于关键词的紧急分流判断（纯闭合词典匹配，无副作用）。"""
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
            keyword_list = [k.strip() for k in re.split(r'[，,;；\\s]+', env_keywords) if k.strip()]
        else:
            keyword_list = DEFAULT_KEYWORDS
    matched = []
    for kw in keyword_list:
        if kw and kw in text and kw not in matched:
            matched.append(kw)

    # 只有整句都是常见科普提问时才排除。含叙述、第二个症状或无法判断时保留条件提示。
    topic_only = re.fullmatch(
        r'(?:(?:老年人|老人|高温天|夏天)?(?:如何|怎样|怎么)(?:预防|防止)(?:中暑|脱水|热射病)'
        r'|(?:什么是|如何预防)(?:中暑|脱水|热射病)|(?:中暑|脱水|热射病)(?:是什么|是什么意思))',
        re.sub(r'[？?！!。\s]', '', text),
    )
    if topic_only:
        matched = []
    is_emergency = bool(matched)
    actions = []
    if is_emergency:
        actions = [
            '如正出现突发或持续胸痛、呼吸困难、意识模糊、昏倒等紧急表现，请立即拨打 120。',
            '高温后即使仍在出汗，意识改变也要紧急处理。不要等待网页或家人回复。网站没有代你呼救。'
        ]

    return {
        'is_emergency': is_emergency,
        'actions': actions,
        'matched_keywords': matched[:10],
        'triage_time': utcnow().isoformat(),
        'disclaimer': '系统提示仅供参考，不能替代医生诊断。'
    }

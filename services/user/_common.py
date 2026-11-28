"""登录后的用户页面共用文案与访问提示。"""
from flask import flash
from flask_login import current_user

from utils.validators import sanitize_input


CARE_ACTION_OPTIONS = [
    {'id': 'remind', 'label': '提醒'},
    {'id': 'neighbor', 'label': '联系邻里'},
    {'id': 'community', 'label': '联系社区'}
]

ANNOUNCE_DISCLAIMER_LINES = [
    '行动/风险提示为通用建议，不提供医疗诊断、处方或治疗建议。',
    '天气与模型数据可能因同步延迟或缺失而偏差，结果仅作行动提醒。',
    '账户及家庭健康资料会按用户主动填写内容保存在服务器；公开传播内容不展示这些资料。',
    '页面内个人阈值与“本机备选联系人”只保存在当前浏览器。'
]
ANNOUNCE_SOURCE_LINES = [
    '天气数据：和风天气（QWeather）API。',
    '行动数据：仅记录短码、社区与行动状态，不含个人身份信息。',
    '社区资源：由社区/管理员维护（避暑点信息）。'
]


def _normalize_code(value):
    if not value:
        return ''
    return sanitize_input(value, max_length=100).strip()


def _require_roles(*roles):
    if getattr(current_user, 'role', None) in roles:
        return True
    flash('权限不足', 'error')
    return False

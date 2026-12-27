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
    '这些是日常建议，不能代替医生的诊断和治疗。',
    '天气更新可能延迟。出门前请再看看当地的天气和官方预警。',
    '你填写的账户和家庭资料存在服务器上。宣传材料不展示这些资料。',
    '风险等级预览设置和本机备选联系人只保存在当前浏览器。'
]
ANNOUNCE_SOURCE_LINES = [
    '照护记录：由老人或家属提交。请不要在群里发短码或家庭专属链接。',
    '避暑地点：由社区或管理员登记。'
]


def _normalize_code(value):
    if not value:
        return ''
    return sanitize_input(value, max_length=100).strip()


def _require_roles(*roles):
    if getattr(current_user, 'role', None) in roles:
        return True
    if getattr(current_user, 'is_guest', False):
        flash('游客模式只能先看看。请注册或登录有权限的账号。', 'info')
    else:
        flash('你现在的账号用不了这个功能，请换个账号登录。', 'error')
    return False

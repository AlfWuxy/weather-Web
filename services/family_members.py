"""家庭成员与画像的读取。"""
import re
from unicodedata import category

from core.db_models import FamilyMember, FamilyMemberProfile
from core.extensions import db
from utils.parsers import safe_json_loads


# 主号以数字收尾，允许原有短号、国际前缀和常用分隔符。
_DIAL_NUMBER = r'(?:[+＋]\s*)?\d(?:[\d\s.．－\-\u2010-\u2014]*\d)?'
_DIAL_GROUP = re.compile(rf'[(（]\s*({_DIAL_NUMBER})\s*[)）]')
_EXTENSION = r'(?:;ext=|ext(?:ension)?\.?|[x#]|转(?:接|分机)?|分机(?:号|号码)?)[\s:：]*\d+'
_TRAILING_EXTENSION = re.compile(rf'(?:[(（]\s*{_EXTENSION}\s*[)）]|{_EXTENSION})\Z', re.IGNORECASE)


def list_members_with_profiles(user_id):
    """按登记时间倒序读取成员及可空画像，同刻时沿用较小成员 ID 在前的顺序。"""
    return (
        db.session.query(FamilyMember, FamilyMemberProfile)
        .select_from(FamilyMember)
        .outerjoin(FamilyMemberProfile, FamilyMemberProfile.member_id == FamilyMember.id)
        .filter(FamilyMember.user_id == user_id)
        .order_by(FamilyMember.created_at.desc(), FamilyMember.id.asc())
        .all()
    )


def _contact_text(value):
    if not isinstance(value, str) or not value.strip():
        return None
    # 拒绝控制字符、换行分段及无法输出为 UTF-8 的孤立代理项，保留其余文本原有写法。
    if any(category(char) in ('Cc', 'Cs', 'Zl', 'Zp') for char in value):
        return None
    return value


def _is_dial_text(phone):
    # 只在校验副本中分离完整分机和数字括号，拨号链接始终使用原文。
    main = _TRAILING_EXTENSION.sub('', phone.strip()).rstrip()
    main = _DIAL_GROUP.sub(r'\1', main)
    return re.fullmatch(_DIAL_NUMBER, main) is not None


def first_emergency_contact(user_id):
    """沿用原查询返回的次序，从本人的画像中找到首个可用的紧急联系人。"""
    # 单独投影联系方式可能改走覆盖索引，改变多位联系人中实际拨出的号码。
    profiles = FamilyMemberProfile.query.join(FamilyMember).filter(FamilyMember.user_id == user_id).all()
    for profile in profiles:
        contact = safe_json_loads(profile.contact_prefs)
        if not isinstance(contact, dict):
            continue
        phone = _contact_text(contact.get('emergency_phone'))
        if not phone or not _is_dial_text(phone):
            continue
        name = _contact_text(contact.get('emergency_name')) or '紧急联系人'
        return {'name': name, 'phone': phone}
    return None

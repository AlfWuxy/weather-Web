"""家庭成员与画像的读取。"""
from core.db_models import FamilyMember, FamilyMemberProfile
from core.extensions import db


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

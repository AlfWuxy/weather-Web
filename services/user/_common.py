# -*- coding: utf-8 -*-
"""User-facing shared constants and helpers."""
import secrets
from datetime import timedelta

from flask import current_app, flash, has_app_context, url_for
from flask_login import current_user

from core.extensions import db
from core.db_models import FamilyMember, Pair, PairActionToken, PairLink, User
from core.resource_budget import ResourceLimitError, setting
from core.security import hash_identifier, hash_pair_token, hash_short_code
from core.time_utils import utcnow
from services.reminder_links import public_link
from utils.validators import sanitize_input


HEAT_RISK_LABELS = {
    'low': '低风险',
    'medium': '中风险',
    'high': '高风险',
    'extreme': '极高'
}

# 照护域采用正向角色清单，社区角色继续由独立 ACL 管理。
CARE_ROLES = frozenset({'user', 'caregiver', 'admin'})

RELAY_STAGE_ORDER = ['none', 'caregiver', 'backup', 'community', 'emergency']
RELAY_STAGE_LABELS = {
    'caregiver': '家属',
    'backup': '备选联系人',
    'community': '社区',
    'emergency': '紧急'
}
AUTO_ESCALATE_AFTER = timedelta(hours=2)
AUTO_ESCALATE_STAGE = 'backup'
DEFAULT_ACTION_TOKEN_TTL_DAYS = 90
DEFAULT_SHORT_CODE_TTL_DAYS = 90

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


def _risk_level_value(label):
    return {
        '低风险': 1,
        '中风险': 2,
        '高风险': 3,
        '极高': 4
    }.get(label, 0)


def _relay_stage_rank(stage):
    if not stage:
        return 0
    try:
        return RELAY_STAGE_ORDER.index(stage)
    except ValueError:
        return 0


def _action_plan(risk_label):
    if risk_label == '极高':
        return [
            {'id': 'stay_cool', 'title': '优先留在凉爽的室内', 'detail': '核对室温和降温设备，暂缓非必要的户外活动。'},
            {'id': 'contact_now', 'title': '联系家人或邻里', 'detail': '确认对方能否帮忙，约好下一次联系时间。'},
            {'id': 'cooling_center', 'title': '提前确认能去哪里避暑', 'detail': '先核实场所是否开放，再安排往返和陪同。'},
        ]
    if risk_label == '高风险':
        return [
            {'id': 'stay_indoor', 'title': '避开最热的时段', 'detail': '出门前核对往返的气温和沿途可休息的地方。'},
            {'id': 'hydrate', 'title': '提前备好饮用水', 'detail': '如有饮水限制，按医生的安排执行。'},
            {'id': 'check_in', 'title': '约好今天的联系时间', 'detail': '和家人商量，若临时需要帮助可以联系谁。'},
        ]
    if risk_label == '中风险':
        return [
            {'id': 'avoid_sun', 'title': '减少连续暴晒', 'detail': '核对往返时段的气温，安排途中休息。'},
            {'id': 'cooling', 'title': '准备遮阳降温物品', 'detail': '核对室温和降温条件，天气炎热时不要只靠电风扇。'},
            {'id': 'watch_signs', 'title': '留意身体感受', 'detail': '不舒服时及时停下休息，必要时寻求帮助。'},
        ]
    return [
        {'id': 'water', 'title': '按需备水和喝水', 'detail': '按平时安排备水，如有饮水限制请遵医嘱。'},
        {'id': 'ventilate', 'title': '先看天气再通风', 'detail': '结合当地空气质量提示和室内外温度决定是否开窗。'},
        {'id': 'shade', 'title': '出门留意遮阳', 'detail': '出发前再看看天气和预警，按需带上遮阳用品。'},
    ]


def _generate_short_code():
    for _ in range(20):
        code = str(secrets.randbelow(100000000)).zfill(8)
        code_hash = hash_short_code(code)
        exists = Pair.query.filter_by(short_code_hash=code_hash).first()
        if not exists:
            exists = PairLink.query.filter_by(short_code_hash=code_hash).first()
        if not exists:
            return code
    raise RuntimeError('短码生成失败，请重试')


def _generate_elder_code():
    for _ in range(20):
        candidate = secrets.token_urlsafe(8)
        if not Pair.query.filter_by(elder_code=candidate).first():
            return candidate
    raise RuntimeError('老人码生成失败，请重试')


def _configured_ttl_days(key, default):
    if not has_app_context():
        return default
    try:
        value = int(current_app.config.get(key, default))
    except (TypeError, ValueError):
        return default
    return max(1, value)


def _short_code_expires_at():
    return utcnow() + timedelta(days=_configured_ttl_days('SHORT_CODE_TTL_DAYS', DEFAULT_SHORT_CODE_TTL_DAYS))


def _action_token_expires_at():
    return utcnow() + timedelta(days=_configured_ttl_days('PAIR_ACTION_TOKEN_TTL_DAYS', DEFAULT_ACTION_TOKEN_TTL_DAYS))


def _create_pair_record(caregiver_id, location_query, member_id=None, flush=False):
    """创建 Pair 记录，供 Web/小程序统一复用。"""
    location_query = sanitize_input(location_query, max_length=200) or ''
    location_query = location_query.strip()
    if not location_query:
        raise ValueError('location_query is required')

    # 与 owner 守卫和调用方成员创建共用 session，避免独立连接与已 flush 写事务自锁。
    locked = db.session.query(User).filter(User.id == caregiver_id, User.deleted_at.is_(None)).update(
        {User.id: User.id}, synchronize_session=False)
    if locked != 1:
        raise ValueError('caregiver not found')
    if Pair.query.filter_by(caregiver_id=caregiver_id).count() >= setting('PAIR_MAX_PER_USER', 20):
        raise ResourceLimitError('照护绑定数量已达到上限')

    # 共用写入口必须自行验证归属，避免调用方遗漏校验后形成跨账号脏关联。
    if member_id not in (None, ''):
        owned_member = FamilyMember.query.filter_by(
            id=member_id,
            user_id=caregiver_id,
        ).first()
        if owned_member is None:
            # 缺失成员与他人成员使用同一错误，避免泄露成员是否存在。
            raise ValueError('member_ownership_mismatch')

    short_code = _generate_short_code()
    pair = Pair(
        caregiver_id=caregiver_id,
        community_code=location_query[:100],
        location_query=location_query,
        member_id=member_id,
        elder_code=_generate_elder_code(),
        short_code=short_code,
        short_code_hash=hash_short_code(short_code),
        short_code_expires_at=_short_code_expires_at(),
        status='active',
        last_active_at=utcnow(),
        created_at=utcnow(),
    )
    db.session.add(pair)
    db.session.flush()  # 同事务内的后续创建也须计入总量，提交仍由调用方控制。
    return pair


def _derive_pair_action_token(record):
    """从令牌记录与服务端 pepper 派生可重复生成的明文 token。"""
    if not record or not getattr(record, 'id', None) or not getattr(record, 'pair_id', None):
        return None
    return hash_identifier(f'pair-action-record:{record.pair_id}:{record.id}')


def _create_pair_action_token(pair, flush=False):
    """创建或复用行动链接 token，数据库始终只保存哈希。"""
    if not pair or not getattr(pair, 'id', None):
        raise ValueError('pair id is required')

    now = utcnow()
    reusable = PairActionToken.query.filter(
        PairActionToken.pair_id == pair.id,
        PairActionToken.revoked_at.is_(None),
        PairActionToken.expires_at >= now,
    ).order_by(PairActionToken.id.desc()).first()
    if reusable:
        token = _derive_pair_action_token(reusable)
        expected_hash = hash_pair_token(token)
        if (
            token
            and expected_hash
            and reusable.token_hash
            and secrets.compare_digest(expected_hash, reusable.token_hash)
        ):
            return reusable, token

    # 清理已经失效的历史记录，避免长期运行后表持续增长。
    PairActionToken.query.filter(
        PairActionToken.pair_id == pair.id,
        PairActionToken.expires_at < now,
    ).delete(synchronize_session=False)

    # 先写入一次性占位哈希取得记录 ID，再用 ID 派生可重建 token。
    placeholder = secrets.token_urlsafe(32)
    record = PairActionToken(
        pair_id=pair.id,
        token_hash=hash_pair_token(f'pending:{placeholder}'),
        expires_at=_action_token_expires_at(),
        created_at=now,
    )
    db.session.add(record)
    db.session.flush()
    token = _derive_pair_action_token(record)
    record.token_hash = hash_pair_token(token)
    if flush:
        db.session.flush()
    return record, token


def _build_pair_action_link(pair, external=True):
    """为照护提醒生成带 token 的行动链接。"""
    _, token = _create_pair_action_token(pair, flush=True)
    return _trusted_public_url(
        'public.elder_token_entry',
        token=token,
        short_code=pair.short_code,
        external=external,
    )


def _trusted_public_url(endpoint, *, external=True, **values):
    """敏感链接只使用配置过的可信公开 origin，绝不采信请求 Host。"""
    path = url_for(endpoint, _external=False, **values)
    return (public_link(path) or path) if external else path


def _create_pair_link_record(caregiver_id, community_code, expires_after=None, flush=False):
    """创建 PairLink 记录，统一短码/token 生成逻辑。"""
    community_code = sanitize_input(community_code, max_length=100) or ''
    community_code = community_code.strip()
    if not community_code:
        raise ValueError('community_code is required')

    short_code = _generate_short_code()
    token = secrets.token_urlsafe(16)
    expires_after = expires_after or timedelta(days=3)
    link = PairLink(
        caregiver_id=caregiver_id,
        short_code=short_code,
        short_code_hash=hash_short_code(short_code),
        token_hash=hash_pair_token(token),
        community_code=community_code,
        expires_at=utcnow() + expires_after,
    )
    db.session.add(link)
    if flush:
        db.session.flush()
    return link, token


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

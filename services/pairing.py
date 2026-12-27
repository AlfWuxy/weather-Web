"""照护配对、邀请码与行动链接，各入口沿用调用方事务。"""
import secrets
from datetime import timedelta

from flask import url_for
from sqlalchemy import select

from core.config import app_setting
from core.constants import DEFAULT_ACTION_TOKEN_TTL_DAYS, DEFAULT_SHORT_CODE_TTL_DAYS
from core.db_models import FamilyMember, Pair, PairActionToken, PairLink, User
from core.extensions import db
from core.resource_budget import ResourceLimitError, setting
from core.security import hash_identifier, hash_pair_token, hash_short_code
from core.time_utils import ensure_utc_aware, utcnow
from services.reminder_links import public_link
from utils.validators import sanitize_input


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
    try:
        value = int(app_setting(key, default))
    except (TypeError, ValueError):
        return default
    return max(1, value)


def _short_code_expires_at():
    return utcnow() + timedelta(days=_configured_ttl_days('SHORT_CODE_TTL_DAYS', DEFAULT_SHORT_CODE_TTL_DAYS))


def _action_token_expires_at():
    return utcnow() + timedelta(days=_configured_ttl_days('PAIR_ACTION_TOKEN_TTL_DAYS', DEFAULT_ACTION_TOKEN_TTL_DAYS))


def members_for_caregiver_pairs(caregiver_id, pairs, *, include_age_gender=False):
    """只读取本页配对中属于当前照护人的成员，未关联和错配均不返回档案。"""
    member_ids = {pair.member_id for pair in pairs if pair.member_id}
    if not member_ids:
        return {}
    fields = (FamilyMember.id, FamilyMember.name, FamilyMember.relation, FamilyMember.chronic_diseases)
    if include_age_gender:
        fields += (FamilyMember.age, FamilyMember.gender)
    members = FamilyMember.query.with_entities(*fields).filter(
        FamilyMember.user_id == caregiver_id,
        FamilyMember.id.in_(member_ids),
    ).all()
    return {member.id: member for member in members}


def create_pair_record(caregiver_id, location_query, member_id=None):
    """创建 Pair 记录，供 Web/小程序统一复用。"""
    location_query = sanitize_input(location_query, max_length=200) or ''
    location_query = location_query.strip()
    if not location_query:
        raise ValueError('location_query is required')

    # 同一事务内先取写锁再计数；SQLite 写锁与 PostgreSQL 行锁均跨 worker 生效。
    # 必须使用调用方 session，避免小程序已 flush 的成员记录与独立连接自锁。
    locked = db.session.query(User).filter(User.id == caregiver_id).update(
        {User.id: User.id}, synchronize_session=False)
    if locked != 1:
        raise ValueError('caregiver not found')
    if Pair.query.filter_by(caregiver_id=caregiver_id).count() >= setting('PAIR_MAX_PER_USER', 20):
        raise ResourceLimitError('照护绑定数量已达到上限')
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
    # flush 使同事务内后续创建也纳入数量约束；提交仍由调用方控制。
    db.session.flush()
    return pair


def _derive_pair_action_token(record):
    """从令牌记录与服务端 pepper 派生可重复生成的明文 token。"""
    if not record or not getattr(record, 'id', None) or not getattr(record, 'pair_id', None):
        return None
    return hash_identifier(f'pair-action-record:{record.pair_id}:{record.id}')


def _token_matching_stored_hash(record):
    token = _derive_pair_action_token(record)
    if not token:
        return None
    expected_hash = hash_pair_token(token)
    if expected_hash and record.token_hash and secrets.compare_digest(expected_hash, record.token_hash):
        return token
    return None


def _reuse_or_issue_action_token(pair_id, reusable, now, flush):
    token = _token_matching_stored_hash(reusable)
    if token:
        return reusable, token

    # 清理已经失效的历史记录，避免长期运行后表持续增长。
    PairActionToken.query.filter(
        PairActionToken.pair_id == pair_id,
        PairActionToken.expires_at < now,
    ).delete(synchronize_session=False)

    # 先写入一次性占位哈希取得记录 ID，再用 ID 派生可重建 token。
    placeholder = secrets.token_urlsafe(32)
    record = PairActionToken(
        pair_id=pair_id,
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


def _active_action_tokens(pair_id, now):
    """单条和批量共用有效期、撤销条件以及最新记录的顺序。"""
    return PairActionToken.query.filter(
        PairActionToken.pair_id == pair_id,
        PairActionToken.revoked_at.is_(None),
        PairActionToken.expires_at >= now,
    ).order_by(PairActionToken.id.desc())


def _create_pair_action_token(pair, flush=False):
    """创建或复用行动链接 token，数据库始终只保存哈希。"""
    if not pair or not getattr(pair, 'id', None):
        raise ValueError('pair id is required')
    now = utcnow()
    reusable = _active_action_tokens(pair.id, now).first()
    return _reuse_or_issue_action_token(pair.id, reusable, now, flush)


def _action_link_url(short_code, token, external):
    path = url_for('public.elder_token_entry', token=token, short_code=short_code, _external=False)
    return (public_link(path) or path) if external else path


def build_pair_action_link(pair, external=True):
    """为已经由调用方确认权限的配对生成行动链接。"""
    _, token = _create_pair_action_token(pair, flush=True)
    return _action_link_url(pair.short_code, token, external)


def _owned_action_link_rows(caregiver_id, pair_ids, now):
    if not pair_ids:
        return {}
    latest_id = (
        _active_action_tokens(Pair.id, now).with_entities(PairActionToken.id)
        .limit(1).correlate(Pair).scalar_subquery()
    )
    # 左连接保留有权首次签发的配对，过滤掉其他照护人的配对。
    rows = db.session.execute(
        select(Pair.id.label('owned_id'), Pair.short_code, PairActionToken.id,
               PairActionToken.pair_id, PairActionToken.token_hash, PairActionToken.expires_at)
        .select_from(Pair)
        .outerjoin(PairActionToken, PairActionToken.id == latest_id)
        .where(Pair.caregiver_id == caregiver_id, Pair.id.in_(pair_ids))
    )
    return {row.owned_id: row for row in rows}


def build_pair_action_links(caregiver_id, pair_ids, *, external=True) -> dict[int, str]:
    """按页面顺序生成本次请求有权获取的链接，事务仍由调用方提交。"""
    ordered_ids = list(dict.fromkeys(pair_ids))
    owned = _owned_action_link_rows(caregiver_id, ordered_ids, utcnow())
    links = {}
    for pair_id in ordered_ids:
        row = owned.get(pair_id)
        if row is None:
            continue
        token = None
        if row.expires_at is not None and ensure_utc_aware(row.expires_at) >= utcnow():
            token = _token_matching_stored_hash(row)
        if token is None:
            # 批读后可能到期、转移归属或已有新链接，补发前再查一次。
            now = utcnow()
            row = _owned_action_link_rows(caregiver_id, [pair_id], now).get(pair_id)
            if row is None:
                continue
            _, token = _reuse_or_issue_action_token(pair_id, row, now, flush=True)
        links[pair_id] = _action_link_url(row.short_code, token, external)
    return links


def create_pair_link_record(caregiver_id, community_code, expires_after=None, flush=False):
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

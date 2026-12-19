# -*- coding: utf-8 -*-
"""User-facing shared constants and helpers."""
import secrets
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

from flask import current_app, flash, has_app_context, url_for
from flask_login import current_user
from sqlalchemy import or_

from core.extensions import db
from core.heat_inputs import heat_notice, outdoor_notices
from core.db_models import CoolingResource, Pair, PairActionToken, PairLink
from core.security import hash_pair_token, hash_short_code
from core.time_utils import utcnow
from services.cooling_service import compute_verify_status
from utils.validators import sanitize_input


HEAT_RISK_LABELS = {
    'low': '低风险',
    'medium': '中风险',
    'high': '高风险',
    'extreme': '极高'
}

# 仅用于照护域正向授权，不改变系统中 community 等角色的全局语义。
CARE_ROLES = frozenset({'user', 'caregiver', 'admin'})

RELAY_STAGE_ORDER = ['none', 'caregiver', 'backup', 'community', 'emergency']
RELAY_STAGE_LABELS = {
    'caregiver': '照护人',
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


def _is_cold_action_context(risk_label, weather_data=None, heat_result=None):
    """只依据当前可核实的低温信号。单独的旧等级或无日期极值不推出低温。"""
    if isinstance(heat_result, dict):
        if heat_result.get('mode') == 'cold' or 'cold' in (heat_result.get('active_hazards') or []):
            return True
    return bool(outdoor_notices(weather_data).get('cold'))


def _cold_action_plan(risk_label):
    """18°C 是 WHO 寒冷季节的一般室内参考，老人所需温度可能更高。

    https://www.ncbi.nlm.nih.gov/books/NBK535281/table/fm-ch1.tab1/
    """
    return [
        {
            'id': 'cold_morning_peak',
            'title': '核对往返时段的低温和风力',
            'detail': '准备保暖衣物，先查路况，再和家人确认接送或改期安排。',
        },
        {
            'id': 'cold_indoor_warmth',
            'title': '测一测室温，冷季一般可参考 18°C',
            'detail': '老人可能需要更暖的环境。核对家中保暖条件和取暖设备。',
        },
        {
            'id': 'cold_bp_meds',
            'title': '按医嘱用药，切勿自行停药',
            'detail': '核对余药和复诊安排。如需调整，请联系医生或药师。',
        },
    ]


def _heat_action_plan(risk_label):
    """沿用既有行动码。不能由户外温度推断室内风扇条件或避暑点已开放。"""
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
        {'id': 'water', 'title': '核对出行所需物品', 'detail': '按平时安排备水，如有饮水限制请遵医嘱。'},
        {'id': 'ventilate', 'title': '先核对室外空气', 'detail': '结合当地空气质量提示和室内外温度决定是否开窗。'},
        {'id': 'shade', 'title': '根据往返天气安排出行', 'detail': '出发前再查看当地预警和天气变化。'},
    ]


def _action_plan(risk_label, *, weather_data=None, heat_result=None):
    """依据本次计算的驱动项给建议，空气或风单独突出时不能套用防暑模板。"""
    if risk_label not in HEAT_RISK_LABELS.values():
        return []
    result = heat_result if isinstance(heat_result, dict) else {}
    if result.get('risk_level') == 'unavailable':
        return []
    active = set(result.get('active_hazards') or [])
    if _is_cold_action_context(risk_label, weather_data, result):
        active.add('cold')
    if 'heat' in active or not active:
        actions = _heat_action_plan(risk_label)
    else:
        actions = []
    if 'cold' in active:
        cold = _cold_action_plan(risk_label)
        actions = [cold[0], actions[0], cold[1]] if actions else cold
    if 'air' in active:
        actions.insert(0, {
            'id': 'air_check',
            'title': '查看当地空气质量提示',
            'detail': '核对空气实况，考虑调整户外活动和开窗时间。',
        })
    if 'wind' in active:
        actions.insert(0, {
            'id': 'wind_check',
            'title': '核对大风提示与沿途路况',
            'detail': '先和家人确认往返是否方便，再决定是否改期。',
        })
    if not active.intersection({'heat', 'cold'}) and active:
        actions.append({'id': 'check_in', 'title': '约好联系时间', 'detail': '临时改期时告诉家人，确认是否需要接送。'})
    return actions


def build_staggered_outdoor_window(
    weather_data=None,
    *,
    sunrise=None,
    sunset=None,
    mode='auto',
):
    """日高低温和日出日落不能确定最适宜的小时，出行前仍要同时核对返程。"""
    cold = bool(outdoor_notices(weather_data).get('cold'))
    hot = bool(heat_notice(weather_data))
    if mode == 'auto':
        mode = 'mixed' if cold and hot else 'cold' if cold else 'warm' if hot else 'unknown'
    need = {
        'cold': '低温和风力',
        'warm': '高温和日晒',
        'mixed': '早晚低温与白天高温',
    }.get(mode, '气温、风力和当地预警')
    return {
        'season': mode,
        'recommended_window': '出门前核对去程和返程的逐小时预报',
        'avoid_window': f'重点查看{need}',
        'sunrise': sunrise or None,
        'sunset': sunset or None,
        'routine_tip': '和家人确认接送时间。缺少逐小时资料时，无法判断哪段时间更适合外出。',
    }


def _cooling_resource_sort_key(resource, now=None):
    status = compute_verify_status(resource, now=now)
    priority = 0 if status == 'verified' else (1 if status == 'stale' else 2)
    verified_at = getattr(resource, 'last_verified_at', None)
    return (
        priority,
        -(verified_at.timestamp() if verified_at else 0.0),
        getattr(resource, 'id', 0) or 0,
    )


def active_cooling_resources_query(*, community_code=None, community_codes=None):
    """构建过滤已核验关闭/预警不开放避暑点的 SQLAlchemy 查询（保留 NULL 未核验行）。"""
    query = CoolingResource.query.filter(
        CoolingResource.is_active.is_(True),
        or_(CoolingResource.verify_status.is_(None), CoolingResource.verify_status != 'closed_reported'),
        or_(CoolingResource.open_during_alert.is_(None), CoolingResource.open_during_alert != 'no'),
    )
    if community_code is not None:
        query = query.filter(CoolingResource.community_code == community_code)
    if community_codes is not None:
        codes = list(community_codes)
        if not codes:
            return query.filter(CoolingResource.id == -1)
        query = query.filter(CoolingResource.community_code.in_(codes))
    return query


def filter_and_sort_cooling_resources(resources, now=None):
    """二级兜底过滤 closed_reported / open_during_alert=='no'，并将 verified 排在最前。"""
    now = now or utcnow()
    eligible = []
    for res in resources or []:
        if getattr(res, 'is_active', True) is False:
            continue
        if (getattr(res, 'verify_status', None) or '') == 'closed_reported':
            continue
        if (getattr(res, 'open_during_alert', None) or '') == 'no':
            continue
        if compute_verify_status(res, now=now) == 'closed_reported':
            continue
        eligible.append(res)
    eligible.sort(key=lambda item: _cooling_resource_sort_key(item, now=now))
    return eligible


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
    if flush:
        db.session.flush()
    return pair


def _create_pair_action_token(pair, flush=False):
    """创建行动链接 token：真随机 opaque，数据库只保存哈希。

    策略（P5 / RT-08）：
    - 明文 = secrets.token_urlsafe(32)，一次生成（约 256 bit 熵），与 pair_id/id 无代数关系
    - 只存 token_hash；服务端无法从 hash 还原旧 plain（故不能「复用同一 URL 明文」）
    - 不在每次签发时吊销全部旧 active：看板每次刷新都会生成链接，若全吊销会误杀已转发的微信链接
    - 清理已过期行；同 pair active 超过上限时吊销最旧的，防止无限膨胀
    """
    if not pair or not getattr(pair, 'id', None):
        raise ValueError('pair id is required')

    now = utcnow()
    max_active = 5

    # 清理已经失效的历史记录，避免长期运行后表持续增长。
    PairActionToken.query.filter(
        PairActionToken.pair_id == pair.id,
        PairActionToken.expires_at < now,
    ).delete(synchronize_session=False)

    # 真随机 opaque：禁止 pair-action-record:{id} 类确定性派生
    token = secrets.token_urlsafe(32)
    record = PairActionToken(
        pair_id=pair.id,
        token_hash=hash_pair_token(token),
        expires_at=_action_token_expires_at(),
        created_at=now,
    )
    db.session.add(record)
    if flush:
        db.session.flush()

    # 仅当 active 过多时裁掉最旧的（不含刚写入的本条）
    active_rows = (
        PairActionToken.query.filter(
            PairActionToken.pair_id == pair.id,
            PairActionToken.revoked_at.is_(None),
            PairActionToken.expires_at >= now,
        )
        .order_by(PairActionToken.id.asc())
        .all()
    )
    overflow = len(active_rows) - max_active
    if overflow > 0:
        for row in active_rows[:overflow]:
            if row.id != getattr(record, 'id', None):
                row.revoked_at = now

    return record, token


def _build_pair_action_link(pair, external=True):
    """为照护提醒生成带 token 的行动链接。"""
    _, token = _create_pair_action_token(pair, flush=True)
    relative_url = url_for(
        'public.elder_token_entry',
        token=token,
        short_code=pair.short_code,
        _external=False,
    )
    if not external:
        return relative_url

    public_base_url = (current_app.config.get('PUBLIC_BASE_URL') or '').strip()
    if not public_base_url:
        return relative_url

    parsed = urlsplit(public_base_url)
    scheme_allowed = parsed.scheme == 'https' or (
        parsed.scheme == 'http' and current_app.debug
    )
    if (
        not scheme_allowed
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return relative_url

    trusted_base = urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path.rstrip('/'),
            '',
            '',
        )
    )
    return f"{trusted_base}{relative_url}"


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
        flash('游客模式只能先看看。注册一个家庭账号，就能添加要关注的老人。', 'info')
    else:
        flash('你现在的账号用不了这个功能，请换个账号登录。', 'error')
    return False

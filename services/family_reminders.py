"""家属私信的入口和有效期。只接受本次已核实归属的记录及天气。"""
import math
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import current_app

from core.security import hash_short_code
from core.time_utils import ensure_utc_aware, utcnow
from services.reminder_links import public_link

_LOCAL = ZoneInfo("Asia/Shanghai")


def family_entry(pair, action_link):
    """签发的链接与短码独立失效，不能把站内路径或无效短码贴到微信。"""
    unavailable = {'link': '', 'code': '', 'label': '', 'lines': []}
    code = getattr(pair, 'short_code', None)
    if (getattr(pair, 'status', None) != 'active' or not isinstance(code, str)
            or not re.fullmatch(r'(?:[0-9]{6}|[0-9]{8})', code)
            or getattr(pair, 'short_code_hash', None) != hash_short_code(code)):
        return unavailable

    expires = getattr(pair, 'short_code_expires_at', None)
    code_active = expires is None or ensure_utc_aware(expires) > utcnow()
    # 外链始终由有权限的页面在服务端生成，不接受页面传回的任意令牌。
    link = ''
    if isinstance(action_link, str) and action_link:
        try:
            url = urlsplit(action_link)
            # /e/ 必须用原短码定位家庭，令牌单独鉴权。过期短码不再作为独立入口列出。
            path = f'{url.path}?short_code={code}'
            trusted = public_link(path)
            if (trusted and action_link in (trusted, path)
                    and (re.fullmatch(r'(?:/[A-Za-z0-9_-]+)*/e/[a-zA-Z0-9_-]+', url.path)
                         or (code_active and url.path == '/action'))):
                link = trusted
        except ValueError:
            pass

    if not code_active and not link:
        return unavailable
    lines = []
    if link:
        lines.append(f'做到了或者需要帮忙，点这里告诉我：{link}')
    else:
        lines.append('打开宜老天气通，点“确认和求助”，输入下面的短码。')
    if code_active:
        lines.append(f'短码：{code}')
    label = '复制链接和短码' if link else '复制短码和说明'
    if not code_active:
        label = '复制链接'
    return {
        'link': link,
        'code': code if code_active else '',
        'label': label,
        'lines': lines,
    }


def _stamp(value):
    """不把服务器当前时间或没有时区的字符串当成气象观测时间。"""
    if isinstance(value, datetime):
        return ensure_utc_aware(value)
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def sharing_window(weather):
    """今日提醒不跨日，且不能超过来源可复核的时效。"""
    if not isinstance(weather, dict) or weather.get('is_mock') or weather.get('is_demo'):
        return None
    now = utcnow()
    stamp = _stamp(weather.get('observed_at') or weather.get('update_time'))
    if stamp is None or stamp > now:
        return None
    try:
        minutes = float(current_app.config.get('WEATHER_OBSERVATION_MAX_AGE_MINUTES', 120))
        if not math.isfinite(minutes) or minutes <= 0:
            return None
        local = now.astimezone(_LOCAL)
        tomorrow = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        deadline = min(tomorrow, stamp + timedelta(minutes=min(minutes, 120)))
        if weather.get('expires_at') is not None:
            expires = _stamp(weather['expires_at'])
            if expires is None:
                return None
            deadline = min(deadline, expires)
        # 显示到分钟，转发截止时刻只提前不延长。
        end = deadline.astimezone(_LOCAL).replace(second=0, microsecond=0)
        if end <= now:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    return {
        'server_ms': math.ceil(now.timestamp() * 1000),
        'end_ms': math.floor(end.timestamp() * 1000),
        'label': f'{end.month}月{end.day}日 {end:%H:%M}',
    }


def greeting(member):
    relation = (getattr(member, 'relation', None) or '').strip()
    if relation in ('母亲', '妈妈', '妈'):
        return '妈，今天要出门吗？走之前咱们再看看天气。'
    if relation in ('父亲', '爸爸', '爸'):
        return '爸，今天要出门吗？走之前咱们再看看天气。'
    return '您今天打算出门吗？出门前，咱们再看看当地的天气和预警。'

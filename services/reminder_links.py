"""转发和推送只允许使用站点预先配置的 HTTPS 地址。"""

import re
from urllib.parse import urlsplit

from flask import current_app


def public_link(path: str) -> str:
    """只接受站内路径。未配置可信域名时保留其他入口，不把请求 Host 放进私信。"""
    base = current_app.config.get('PUBLIC_BASE_URL')
    if not isinstance(base, str) or not isinstance(path, str):
        return ''
    if (not path.startswith('/') or path.startswith('//')
            or re.search(r'[\s\x00-\x1f\x7f\\]', base + path)):
        return ''
    try:
        origin = urlsplit(base)
    except ValueError:
        return ''
    # 与部署契约一致，只使用标准 TLS 端口和域名，拒绝账号、路径和参数。
    if (origin.scheme != 'https' or origin.path not in ('', '/')
            or '?' in base or '#' in base
            or not re.fullmatch(r'[A-Za-z0-9.-]+(?::443)?', origin.netloc)):
        return ''
    host = origin.hostname or ''
    labels = host.split('.')
    if (len(host) > 253 or len(labels) < 2 or labels[-1].isdigit()
            or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', name) for name in labels)):
        return ''
    return f"https://{origin.netloc}{path}"

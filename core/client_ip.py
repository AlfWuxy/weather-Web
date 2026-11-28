"""按受信代理配置解析请求来源，供审计、限流及小程序共同使用。"""
import ipaddress
import logging

from flask import current_app, request

logger = logging.getLogger(__name__)

_TRUSTED_PROXY_CACHE_KEY = 'trusted_proxy_cidrs_cache'
_TRUSTED_PROXY_CACHE_RAW_KEY = 'trusted_proxy_cidrs_raw'


def _parse_ip(value):
    if not value:
        return None
    try:
        return ipaddress.ip_address(str(value).strip())
    except (ValueError, TypeError):
        return None


def _tokenize_cidrs(raw):
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        parts = [str(item).strip() for item in raw if str(item).strip()]
    else:
        parts = [part.strip() for part in str(raw).replace(';', ',').split(',') if part.strip()]
    tokens = []
    for part in parts:
        tokens.extend([sub for sub in part.split() if sub])
    return tokens


def _trusted_proxy_networks():
    raw = current_app.config.get('TRUSTED_PROXY_CIDRS', '127.0.0.1/32,::1/128')
    cache_raw = current_app.extensions.get(_TRUSTED_PROXY_CACHE_RAW_KEY)
    cache_nets = current_app.extensions.get(_TRUSTED_PROXY_CACHE_KEY)
    if cache_raw == raw and isinstance(cache_nets, tuple):
        return cache_nets

    networks = []
    for token in _tokenize_cidrs(raw):
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("忽略无效 TRUSTED_PROXY_CIDRS 项: %s", token)

    result = tuple(networks)
    current_app.extensions[_TRUSTED_PROXY_CACHE_RAW_KEY] = raw
    current_app.extensions[_TRUSTED_PROXY_CACHE_KEY] = result
    return result


def _ip_in_trusted_networks(ip_obj, networks):
    return any(ip_obj in net for net in networks)


def _masked_ip_prefix(ip_obj):
    if ip_obj is None:
        return None
    if ip_obj.version == 4:
        octets = ip_obj.exploded.split('.')
        return f"{octets[0]}.{octets[1]}.{octets[2]}.0/24"
    hextets = ip_obj.exploded.split(':')
    return f"{hextets[0]}:{hextets[1]}:{hextets[2]}::/48"


def client_ip_context():
    """提取客户端IP上下文：受信代理边界、来源、隐私化信息。"""
    remote_ip = _parse_ip(request.remote_addr)
    forwarded = request.headers.get('X-Forwarded-For', '')

    source = 'remote_addr'
    via_trusted_proxy = False
    client_ip = remote_ip

    if remote_ip and forwarded:
        networks = _trusted_proxy_networks()
        via_trusted_proxy = _ip_in_trusted_networks(remote_ip, networks)
        if via_trusted_proxy:
            forwarded_ips = []
            for token in forwarded.split(','):
                ip_obj = _parse_ip(token)
                if ip_obj is None:
                    logger.debug("X-Forwarded-For 中存在无效 IP，已忽略: %s", str(token)[:50])
                    continue
                forwarded_ips.append(ip_obj)
            if forwarded_ips:
                # 从右向左剥离受信代理，取最后一个非受信IP
                for candidate in reversed(forwarded_ips):
                    if not _ip_in_trusted_networks(candidate, networks):
                        client_ip = candidate
                        break
                else:
                    # 理论上很少出现：链路中均是受信代理，回退左端
                    client_ip = forwarded_ips[0]
                source = 'x_forwarded_for'

    client_ip_text = str(client_ip) if client_ip is not None else None
    return {
        'client_ip': client_ip_text,
        'ip_prefix': _masked_ip_prefix(client_ip),
        'ip_source': source,
        'via_trusted_proxy': via_trusted_proxy,
    }


def client_ip():
    """兼容旧调用：返回解析后的客户端 IP（不建议直接落库）。"""
    return client_ip_context().get('client_ip')

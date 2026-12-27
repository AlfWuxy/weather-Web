"""天气产品的通用状态检查。来源、时效和字段必填条件由各产品另行校验。"""

_NEGATIVE = ('is_demo', 'is_mock', 'is_stale', 'negative_cache', 'error')
_POSITIVE = ('success', 'available')
_ALIASES = ('source', 'data_source')
SOURCE_FIELDS = (*_NEGATIVE, *_POSITIVE, *_ALIASES, 'data_tier')


def valid_source_flags(record, source=None) -> bool:
    """在投影字段前核验本层记录。可缺省的标志若存在，必须是明确的布尔值。"""
    if not isinstance(record, dict):
        return False
    if any(record.get(key, False) is not False for key in _NEGATIVE):
        return False
    if any(record.get(key, True) is not True for key in _POSITIVE):
        return False
    if 'data_tier' in record:
        tier = record['data_tier']
        if not isinstance(tier, str) or tier.strip().lower() in ('', 'mock', 'demo', 'stale', 'unavailable'):
            return False
    return source is None or all(record.get(key, source) == source for key in _ALIASES)

"""只读取历史记录里结构完整的展示项，不重新评分，也不回写旧记录。"""

import math

from utils.parsers import safe_json_loads


_LEVELS = ('低风险', '中风险', '高风险')


def _number(value, lower=0, upper=100):
    return type(value) in (int, float) and lower <= value <= upper and math.isfinite(value)


def _label(value):
    return isinstance(value, str) and value.strip() != ''


def _object(value):
    return value if isinstance(value, dict) else {}


def _valid_paths(rows):
    if not isinstance(rows, list) or len(rows) != 4:
        return False
    for row in rows:
        if not isinstance(row, dict) or not _label(row.get('name')):
            return False
        if not _number(row.get('score')) or not _number(row.get('contribution')):
            return False
        if not _number(row.get('weight'), 0, 1) or row['weight'] == 0:
            return False
        # 分项和贡献分别保留一位、两位小数。
        if abs(row['score'] * row['weight'] - row['contribution']) > .05 * row['weight'] + .005001:
            return False
    return (
        len({row['name'] for row in rows}) == 4
        and abs(sum(row['weight'] for row in rows) - 1) < 1e-9
    )


def _valid_changes(data, paths, original):
    rows = data.get('scenarios')
    if not paths or original not in _LEVELS or not isinstance(rows, list) or len(rows) != 4:
        return False
    if type(data.get('changed_count')) is not int:
        return False
    for row, path in zip(rows, paths):
        if not isinstance(row, dict) or row.get('omit') != path['name']:
            return False
        if not _number(row.get('score')) or row.get('level') not in _LEVELS:
            return False
        if row.get('changed') is not (row['level'] != original):
            return False
        # 舍入后恰等于切点的存量分数可能来自相邻两档。
        lo, hi = ((0, 40), (40, 70), (70, 100))[_LEVELS.index(row['level'])]
        if not lo <= row['score'] <= hi:
            return False
        kept = [p for p in paths if p is not path]
        total = sum(p['weight'] for p in kept)
        if not total > 0 or abs(
            sum(p['score'] * p['weight'] for p in kept) / total - row['score']
        ) > .100001:
            return False
    return data['changed_count'] == sum(row['changed'] for row in rows)


def assessment_community(data):
    """个人页只保留背景资料的类型，不向个人端传递社区就诊人数和比率。"""
    return {key: data[key] for key in (
        'community', 'source', 'vulnerability_source', 'vulnerability_index',
        'vulnerability_level', 'burden_available', 'imputed',
    ) if key in data}


def history_context(record):
    """模板只接收筛过的字段。旧矩阵、旧概率及无法复核的分项均不透传。"""
    payload = _object(safe_json_loads(getattr(record, 'explain', None)))
    raw = _object(payload.get('academic_profile'))
    weather = _object(raw.get('weather'))
    reference = {}
    if weather.get('data_source') == 'QWeather':
        reference['source'] = 'QWeather'
    for key, low, high in [('temperature', -90, 65), ('humidity', 0, 100)]:
        if _number(weather.get(key), low, high):
            reference[key] = weather[key]
    for key in ('weather_condition', 'condition'):
        if _label(weather.get(key)):
            reference['condition'] = weather[key]
            break
    details = _object(raw.get('fusion_breakdown'))
    paths = raw.get('model_paths')
    if not _valid_paths(paths):
        paths = []
    changes = _object(raw.get('path_sensitivity'))
    if not _valid_changes(changes, paths, getattr(record, 'risk_level', None)):
        changes = None
    advice = safe_json_loads(getattr(record, 'recommendations', None), [])
    items = []
    if isinstance(advice, list):
        for item in advice:
            if isinstance(item, dict):
                item = item.get('advice') or item.get('description') or item.get('category')
            if _label(item):
                items.append(item)
    return {
        'assessment_academic': {
            'weather': reference, 'model_paths': paths, 'path_sensitivity': changes,
            'community_context': assessment_community(_object(raw.get('community_context'))),
            'fusion_breakdown': {
                key: details[key] for key in (
                    'path_fused_score', 'chronic_overall_score', 'contribution_total', 'final_score'
                ) if _number(details.get(key), 0, 100.02)
            },
        },
        'assessment_recommendations': items,
        'assessment_score': record.risk_score if _number(getattr(record, 'risk_score', None)) else None,
        'assessment_level': record.risk_level if getattr(record, 'risk_level', None) in _LEVELS else None,
    }

"""从已保存的个人评估提取展示值，正式记录和游客快照遵循同一规则。"""
import logging

from utils.parsers import parse_display_json, parse_finite_number, safe_json_loads

logger = logging.getLogger(__name__)


def _display_score(value):
    """旧记录越界或缺失时不推测分值，保留整数的显示格式。"""
    score = parse_finite_number(value)
    if score is None or not 0 <= score <= 100:
        return '--'
    return value if type(value) is int else round(score, 1)


def _saved_text(*values):
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        # JSON 转义能携带孤立代理项，直接输出会使整页无法编码。
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            continue
        return value.strip()
    return None


def _assessment_fields(value, *, numbers=(), texts=()):
    """只取页面所需字段；有效的数字文本保留原精度和写法。"""
    if not isinstance(value, dict):
        return {}
    fields = {key: value[key] for key in numbers if parse_finite_number(value.get(key)) is not None}
    for key in texts:
        text = _saved_text(value.get(key))
        if text is not None:
            fields[key] = text
    return fields


def _assessment_paths(rows):
    paths = []
    if not isinstance(rows, list):
        return paths
    for row in rows:
        if not isinstance(row, dict):
            continue
        path = _assessment_fields(row, numbers=('score', 'contribution'), texts=('name',))
        stored_weight = row.get('weight')
        weight = parse_finite_number(stored_weight)
        if weight is not None and 0 <= weight <= 1:
            # 沿用旧页面对整型、浮点权重各自的显示精度。
            percent = stored_weight * 100 if isinstance(stored_weight, int) else round(weight * 100, 1)
            path['weight_label'] = f'{percent}%'
        if path:
            paths.append(path)
    return paths


def _assessment_community(value):
    if not isinstance(value, dict):
        return {}
    community = _assessment_fields(
        value, numbers=('vulnerability_index', 'cases_30d', 'burden_per_1000'),
        texts=('community', 'vulnerability_level', 'source', 'vulnerability_source'),
    )
    # 老记录缺少可用性标记或显式保存 null 时沿用数值，其他情况须明确为布尔真值。
    available = value.get('burden_available')
    if available is not None and available is not True:
        community.pop('burden_per_1000', None)
    warnings = value.get('warnings')
    community['has_warnings'] = isinstance(warnings, list) and any(_saved_text(item) for item in warnings)
    return community


def _assessment_academic_summary(raw_explain):
    """读取评估当时保存的摘要，供普通账号和游客的结果页使用。"""
    explain = safe_json_loads(raw_explain, {}) if raw_explain else {}
    academic = explain.get('academic_profile') if isinstance(explain, dict) else None
    if not isinstance(academic, dict):
        academic = {}

    weather = _assessment_fields(academic.get('weather'), numbers=('temperature', 'humidity'),
                                 texts=('weather_condition', 'condition'))
    weather['weather_condition'] = weather.get('weather_condition') or weather.get('condition') or '本次评估摘要缺少天气状况'
    return {
        'weather': weather,
        'risk_interval': _assessment_fields(academic.get('risk_interval'), numbers=('low', 'high'), texts=('label',)),
        'fusion_breakdown': _assessment_fields(
            academic.get('fusion_breakdown'), numbers=('path_fused_score', 'chronic_overall_score',
                                                       'contribution_total', 'final_score'),
        ),
        'impact_likelihood': _assessment_fields(
            academic.get('impact_likelihood'),
            numbers=('impact_score', 'likelihood_raw_score', 'certainty_adjustment', 'likelihood_score', 'matrix_score'),
            texts=('impact_bucket', 'likelihood_bucket'),
        ),
        'community_context': _assessment_community(academic.get('community_context')),
        'model_paths': _assessment_paths(academic.get('model_paths')),
    }


def _recommendation_texts(items, limit):
    """按保存顺序提取新旧格式的有效建议，两个页面有各自的条数限制。"""
    advice = []
    if not isinstance(items, list):
        return advice
    for item in items:
        if isinstance(item, dict):
            text = _saved_text(item.get('advice'), item.get('description'), item.get('category'))
        else:
            text = _saved_text(item)
        if text:
            advice.append(text)
            if len(advice) == limit:
                break
    return advice


def assessment_summary(record):
    """详情页只接收可显示的字段。建议沿用模板原有的字节和深度限制。"""
    if record is None:
        return None
    return {
        'risk_level': _saved_text(record.risk_level),
        'risk_score': _display_score(record.risk_score),
        'assessment_date': record.assessment_date,
        'recommendations': _recommendation_texts(parse_display_json(record.recommendations, logger=logger), 4),
        **_assessment_academic_summary(record.explain),
    }


def _elder_actions(record):
    """优先采用已存行动。没有可用行动时按老人页原有的读取范围回退到建议。"""
    snapshot = safe_json_loads(record.explain, {}) if record.explain else {}
    explain = snapshot.get('explain') if isinstance(snapshot, dict) else None
    actions = explain.get('actions') if isinstance(explain, dict) else None
    results = []
    if isinstance(actions, list):
        for action in actions:
            if isinstance(action, dict):
                title = _saved_text(action.get('title'))
                detail = _saved_text(action.get('detail'))
                if title or detail:
                    results.append({'title': title or '', 'detail': detail or ''})
            elif text := _saved_text(action):
                results.append(text)
            if len(results) == 3:
                break
    if results:
        return results
    return _recommendation_texts(safe_json_loads(record.recommendations, []), 3)


def elder_summary(record):
    """老人页沿用已存空等级。缺少记录或等级无效时由模板显示缺测。"""
    if record is None:
        return None, []
    level = record.risk_level
    return ('' if level == '' else _saved_text(level)), _elder_actions(record)

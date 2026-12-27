# -*- coding: utf-8 -*-
"""User-facing helper utilities."""
from flask import url_for
from flask_login import current_user

from core.time_utils import now_local
from services.family_reminders import family_entry, greeting

from services.care_guidance import HEAT_RISK_LABELS, action_plan

from ._common import (
    ANNOUNCE_DISCLAIMER_LINES,
    ANNOUNCE_SOURCE_LINES,
    _normalize_code,
)


def _build_risk_counts(statuses):
    counts = dict.fromkeys(HEAT_RISK_LABELS.values(), 0)
    confirmed = dict.fromkeys(HEAT_RISK_LABELS.values(), 0)
    for status in statuses:
        label = status.risk_level or '低风险'
        if label not in counts:
            continue
        counts[label] += 1
        if status.confirmed_at:
            confirmed[label] += 1
    return counts, confirmed


def _build_outreach_suggestions(total_people, confirmed_count, help_count, escalation_count, risk_distribution):
    suggestions = []
    extreme_count = risk_distribution.get('极高', 0)
    high_count = risk_distribution.get('高风险', 0) + extreme_count
    if total_people <= 0:
        suggestions.append('优先完成短码绑定，建立行动名单。')
        return suggestions
    pending = max(total_people - confirmed_count, 0)
    if pending > 0:
        suggestions.append(f'仍有{pending}户未确认，优先联系高风险家庭。')
    if extreme_count > 0:
        suggestions.append(f'极高风险{extreme_count}户，建议当天优先确认。')
    if high_count > 0:
        suggestions.append(f'高风险{high_count}户，建议当天上门或电话提醒。')
    if escalation_count > 0:
        suggestions.append('升级链已触发，安排社区人员跟进并记录进展。')
    if help_count > 0:
        suggestions.append('已有家庭求助，请优先处理并回访。')
    if not suggestions:
        suggestions.append('确认率良好，继续关注天气变化与行动完成度。')
    return suggestions[:3]


def _reminder_entry(pair, action_link):
    return family_entry(pair, action_link)


def _build_caregiver_message(pair, alert_kind=None, weather_data=None, member=None, action_link=None,
                             *, entry=None, window=None, risk_label=None, actions=()):
    """只转发当前天气与进入说明，姓名、详细地址和健康档案不进入剪贴板。"""
    entry = entry or _reminder_entry(pair, action_link)
    if not entry['lines']:
        return ''
    lines = [greeting(member)]
    if window:
        lines.append(f"这份天气有效到北京时间 {window['label']}。")
        if risk_label:
            lines.append(f'高温风险等级：{risk_label}。')
        if alert_kind == 'cold':
            lines.append(f"今天最低约 {float(weather_data['temperature_min']):.0f}°C。出门穿暖和些，留意脚下。")
        elif alert_kind == 'heat':
            lines.append(f"今天最高约 {float(weather_data['temperature_max']):.0f}°C。天热，尽量挑凉快的时候出门。")
        if actions:
            lines.append('今天可以做的事')
            lines.extend(f'- {item["title"]}：{item["detail"]}' for item in actions)
        lines.append('这些是日常提醒，不能代替官方预警和医生的建议。')
    else:
        lines.append('现在没有可转发的最新天气，请再查一下当地的天气和预警。')
    lines.extend(entry['lines'])
    lines.append('要我帮忙就给我打电话。着急时别等网页回复。')
    return '\n'.join(lines)


def _build_community_message(community_code, risk_label, resources):
    action_link = url_for('public.action_check', _external=True)
    lines = [
        '【社区高温行动提醒】',
        f'社区：{community_code}',
        f'今日热风险：{risk_label}',
        '行动建议（非医疗诊断/治疗）：'
    ]
    for item in action_plan(risk_label):
        lines.append(f'- {item["title"]}：{item["detail"]}')
    if resources:
        lines.append('附近避暑点可参考：')
        for item in resources[:3]:
            name_line = f'- {item.name}'
            if item.address_hint:
                name_line += f'（{item.address_hint}）'
            lines.append(name_line)
    lines.append(f'行动入口：{action_link}')
    lines.append('如需帮助请联系社区服务人员。')
    return '\n'.join(lines)


def _build_announce_message(title, location, risk_label, actions, extra_lines=None, updated_at=None):
    if updated_at is None:
        updated_at = now_local()
    lines = [
        f'【{title}】',
        f'地点：{location}',
        f'今日热风险：{risk_label}'
    ]
    if extra_lines:
        lines.extend(extra_lines)
    if actions:
        lines.append('行动建议：')
        for item in actions[:3]:
            lines.append(f'- {item["title"]}：{item["detail"]}')
    lines.append('免责声明：')
    lines.extend([f'- {item}' for item in ANNOUNCE_DISCLAIMER_LINES])
    lines.append('数据来源：')
    lines.extend([f'- {item}' for item in ANNOUNCE_SOURCE_LINES])
    lines.append(f'更新时间：{updated_at.strftime("%Y-%m-%d %H:%M")}')
    return '\n'.join(lines)


def _community_access_allowed(community_code):
    if getattr(current_user, 'role', None) == 'admin':
        return True
    if getattr(current_user, 'role', None) != 'community':
        return False
    user_code = _normalize_code(getattr(current_user, 'authorized_community', None))
    return bool(user_code) and user_code == community_code

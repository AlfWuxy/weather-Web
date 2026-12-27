# -*- coding: utf-8 -*-
"""User-facing helper utilities."""
from flask import url_for
from flask_login import current_user

from core.time_utils import now_local
from services.family_reminders import family_entry, greeting

from services.care_guidance import HEAT_RISK_LABELS, action_plan

from ._common import (
    ANNOUNCE_DISCLAIMER_LINES,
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
    # 求助和跟进单列在前，避免被风险提示挤出前三条。今天有求助记录不代表求助仍未处理。
    suggestions = []
    if help_count > 0:
        suggestions.append('今天有求助记录，请先联系家人，核实还有谁需要帮忙。')
    if escalation_count > 0:
        suggestions.append('有家庭需要跟进。请直接联系对方，确认谁能帮忙。')
    if total_people <= 0:
        suggestions.append('目前没有有效的照护关系，请先核对社区名单。')
        return suggestions
    high_count = risk_distribution.get('高风险', 0) + risk_distribution.get('极高', 0)
    if high_count > 0:
        suggestions.append(f'风险汇总里有 {high_count} 组记录为高风险或极高风险，请优先联系。')
    pending = max(total_people - confirmed_count, 0)
    if pending > 0:
        suggestions.append(f'还有 {pending} 组没有提交确认，建议分批联系。')
    if not suggestions:
        suggestions.append('今天都已提交确认。请继续留意天气变化。')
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


def _build_community_message(community_code, risk_label, resources, *, window=None, include_entry=True):
    from services.reminder_links import public_link

    lines = []
    if window:
        generated_at = now_local()
        lines = [
            '【社区高温提醒】',
            f'社区：{community_code}',
            f'生成于 {generated_at.month}月{generated_at.day}日 {generated_at:%H:%M}',
            f'今天的风险等级：{risk_label}',
        ]
        lines.append(f"这份天气有效到北京时间 {window['label']}。")
        lines.append(f"数据来源：{window['source']}")
        lines.append('今天可以做的事（不是医疗诊断或治疗建议）：')
        for item in action_plan(risk_label):
            lines.append(f'- {item["title"]}：{item["detail"]}')
        if resources:
            lines.append('已登记的避暑地点（出发前先问清开没开门）：')
            for item in resources[:3]:
                name_line = f'- {item.name}'
                if item.address_hint:
                    name_line += f'（{item.address_hint}）'
                lines.append(name_line)
    if include_entry:
        action_link = public_link(url_for('public.action_check', _external=False))
        lines.append(f'确认和求助：{action_link}' if action_link else '在宜老天气通里打开“确认和求助”。')
    lines.append('如需帮助请联系社区服务人员。')
    return '\n'.join(lines)


def _build_announce_message(title, location, risk_label, actions, extra_lines=None, updated_at=None,
                            *, source_lines, window):
    if updated_at is None:
        updated_at = now_local()
    lines = [
        f'【{title}】',
        f'地点：{location}',
        f'今天的风险等级：{risk_label}',
        f"这份天气有效到北京时间 {window['label']}。",
    ]
    if extra_lines:
        lines.extend(extra_lines)
    if actions:
        lines.append('今天可以做的事：')
        for item in actions[:3]:
            lines.append(f'- {item["title"]}：{item["detail"]}')
    lines.append('使用说明：')
    lines.extend([f'- {item}' for item in ANNOUNCE_DISCLAIMER_LINES])
    lines.append('数据来源：')
    lines.extend([f'- {item}' for item in source_lines])
    lines.append(f'生成于 {updated_at.month}月{updated_at.day}日 {updated_at:%H:%M}')
    return '\n'.join(lines)


def _community_access_allowed(community_code):
    if getattr(current_user, 'role', None) == 'admin':
        return True
    if getattr(current_user, 'role', None) != 'community':
        return False
    user_code = _normalize_code(getattr(current_user, 'authorized_community', None))
    return bool(user_code) and user_code == community_code

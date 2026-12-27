# -*- coding: utf-8 -*-
"""User-facing helper utilities."""
import json
from datetime import timedelta

from flask import current_app
from flask_login import current_user

from core.extensions import db
from core.security import hash_short_code
from core.time_utils import now_local, today_local, utcnow, ensure_utc_aware
from core.weather import is_demo_mode
from core.db_models import DailyStatus, Pair
from services.care_action_service import is_effective_confirmation
from services.community_daily_service import (
    build_community_household_metrics,
    outreach_summary,
    refresh_community_daily as _refresh_community_daily,
)
from services.family_reminders import family_entry, greeting

from ._common import (
    ANNOUNCE_DISCLAIMER_LINES,
    AUTO_ESCALATE_AFTER,
    AUTO_ESCALATE_STAGE,
    _action_plan,
    _generate_elder_code,
    _generate_short_code,
    _normalize_code,
    _relay_stage_rank,
    _risk_level_value,
    _trusted_public_url,
)

_MISSING = object()


def _formal_miniprogram_action_handoff_lines():
    """返回正式网页统一的小程序行动交接，不携带家庭链接或短码。"""
    return [
        '在微信里搜索小程序“宜老平安”，进入“宜老天气通”。',
        '登录后点底部的“照护”，打开“家庭照护”，找到家人，再点“确认和求助”。',
    ]


def _auto_escalate_overdue_statuses(statuses, status_date, target_stage=AUTO_ESCALATE_STAGE):
    if not statuses:
        return 0
    now = utcnow()
    target_rank = _relay_stage_rank(target_stage)
    updated_communities = set()
    updated_count = 0
    for status in statuses:
        if is_effective_confirmation(status):
            continue
        if not status.created_at:
            continue
        # 确保从数据库读取的 datetime 是 UTC aware 的
        if now - ensure_utc_aware(status.created_at) <= AUTO_ESCALATE_AFTER:
            continue
        if _relay_stage_rank(status.relay_stage) >= target_rank:
            continue
        status.relay_stage = target_stage
        updated_communities.add(status.community_code)
        updated_count += 1
    if updated_communities:
        db.session.commit()
        for code in updated_communities:
            _refresh_community_daily(code, status_date)
    return updated_count

def _build_recent_series(pair_id, days=7):
    end_date = today_local()
    start_date = end_date - timedelta(days=days - 1)
    statuses = DailyStatus.query.filter(
        DailyStatus.pair_id == pair_id,
        DailyStatus.status_date >= start_date,
        DailyStatus.status_date <= end_date
    ).all()
    status_map = {item.status_date: item for item in statuses}
    series = []
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        status = status_map.get(day)
        risk_label = status.risk_level if status else None
        series.append({
            'date': day.strftime('%m-%d'),
            'risk_label': risk_label,
            'risk_value': _risk_level_value(risk_label),
            'confirmed': 1 if is_effective_confirmation(status) else 0
        })
    return series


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
        suggestions.append(f'风险汇总里有 {high_count} 户记录为高风险或极高风险，请优先联系。')
    pending = max(total_people - confirmed_count, 0)
    if pending > 0:
        suggestions.append(f'还有 {pending} 户没有确认做过哪些事，建议分批联系。')
    if not suggestions:
        suggestions.append('今天都已确认做过至少一件事。请继续留意天气变化。')
    return suggestions[:3]


def _reminder_entry(pair, action_link):
    if current_app.config.get('WECHAT_FORMAL_RUNTIME'):
        return {'link': '', 'code': '', 'label': '复制小程序操作说明',
                'lines': _formal_miniprogram_action_handoff_lines()}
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
    if not current_app.config.get('WECHAT_FORMAL_RUNTIME'):
        lines.append('网页上确认做过的事需要登录，求助可以直接用家人给的入口。')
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
        for item in _action_plan(risk_label):
            lines.append(f'- {item["title"]}：{item["detail"]}')
        if resources:
            lines.append('已登记的避暑地点（出发前先问清开没开门）：')
            for item in resources[:3]:
                name_line = f'- {item.name}'
                if item.address_hint:
                    name_line += f'（{item.address_hint}）'
                lines.append(name_line)
    if include_entry and current_app.config.get('WECHAT_FORMAL_RUNTIME'):
        lines.extend(_formal_miniprogram_action_handoff_lines())
    elif include_entry:
        action_link = public_link(_trusted_public_url('public.action_check', external=False))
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


def _ensure_demo_statuses(community_code, status_date, caregiver_id=None, pair_count=3):
    if not is_demo_mode():
        return
    if not community_code:
        return
    existing = DailyStatus.query.filter_by(
        community_code=community_code,
        status_date=status_date
    ).count()
    if existing:
        return

    pairs = Pair.query.filter_by(
        community_code=community_code,
        status='active'
    ).limit(pair_count).all()
    if not pairs:
        if caregiver_id is None:
            caregiver_id = current_user.id
        for _ in range(pair_count):
            from services.user._common import _create_pair_record
            pair = _create_pair_record(caregiver_id, community_code)
            pairs.append(pair)
        db.session.flush()

    now = utcnow()
    risk_labels = ['低风险', '中风险', '高风险', '极高']
    for idx, pair in enumerate(pairs):
        status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
        if status:
            continue
        label = risk_labels[min(idx, len(risk_labels) - 1)]
        status = DailyStatus(
            pair_id=pair.id,
            status_date=status_date,
            community_code=pair.community_code,
            risk_level=label,
            confirmed_at=now - timedelta(hours=idx + 1) if idx % 2 == 0 else None,
            actions_done_count=1 if idx % 2 == 0 else 0,
            elder_actions=(
                json.dumps(['drink_water'], ensure_ascii=False)
                if idx % 2 == 0
                else None
            ),
            help_flag=idx == 2,
            relay_stage='caregiver' if idx == 2 else 'none'
        )
        db.session.add(status)
    db.session.commit()
    _refresh_community_daily(community_code, status_date)


def _user_acl_community(user=None):
    """返回可信运营社区；空授权保持为空，禁止回退定位字段。"""
    actor = user or current_user
    return _normalize_code(getattr(actor, 'authorized_community', None)) or None


def _community_access_allowed(community_code):
    if getattr(current_user, 'role', None) == 'admin':
        return True
    target_code = _normalize_code(community_code)
    user_code = _user_acl_community()
    return bool(target_code and user_code) and user_code == target_code


def _build_community_snapshot(community_code, status_date, record=_MISSING, statuses=_MISSING):
    # record 仅为旧批量调用保留；所有派生值统一从当前 active 家庭重算。
    _ = record
    metrics = build_community_household_metrics(
        community_code,
        status_date,
        statuses=None if statuses is _MISSING else statuses,
    )
    total_people = metrics['total_people']
    confirmed_count = metrics['confirmed_count']
    help_count = metrics['help_count']
    escalation_count = metrics['escalation_count']
    confirm_rate = (confirmed_count / total_people) if total_people else 0
    escalation_rate = (escalation_count / total_people) if total_people else 0
    help_rate = (help_count / total_people) if total_people else 0
    return {
        'total_people': total_people,
        'confirm_rate': round(confirm_rate, 4),
        'escalation_rate': round(escalation_rate, 4),
        'risk_distribution': metrics['risk_distribution'],
        'confirmed_risk_distribution': metrics['confirmed_risk_distribution'],
        'confirmed_count': confirmed_count,
        'help_count': help_count,
        'escalation_count': escalation_count,
        'outreach_summary': outreach_summary(
            total_people,
            confirmed_count,
            help_count,
            escalation_count,
        ),
        'help_rate': round(help_rate, 4),
        'flag_count': escalation_count
    }

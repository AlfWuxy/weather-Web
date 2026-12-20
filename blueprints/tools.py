# -*- coding: utf-8 -*-
"""Tooling and prediction pages."""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from core.db_models import FamilyMember
from core.guest import is_guest_user
from core.time_utils import today_local
from core.weather import (
    get_openmeteo_forecast_with_cache,
    get_qweather_forecast_with_cache,
    get_weather_with_cache,
)
from services.chronic_risk_service import get_chronic_service
from services.forecast_cards import build_forecast_cards
from services.forecast_service import get_forecast_service
from services.ml_prediction_service import get_ml_service
from services.user._common import CARE_ROLES
from utils.parsers import parse_int

bp = Blueprint('tools', __name__)


def _tool_family_members():
    """返回当前用户可选的家庭成员。"""
    if getattr(current_user, 'role', None) == 'guest':
        return []
    return FamilyMember.query.filter_by(user_id=current_user.id).order_by(FamilyMember.created_at.desc()).all()


def _selected_member(member_id):
    """按当前用户范围解析家庭成员。"""
    parsed_id = parse_int(member_id)
    if not parsed_id or getattr(current_user, 'role', None) == 'guest':
        return None
    return FamilyMember.query.filter_by(id=parsed_id, user_id=current_user.id).first()


def _guest_demo_flag():
    """标记当前页面是否处于游客演示模式。"""
    return is_guest_user(current_user)


@bp.route('/ml-prediction', methods=['GET', 'POST'], endpoint='ml_prediction')
@login_required
def ml_prediction():
    """实时天气单列展示。完整日汇总到齐后才能按历史就诊小时对照类别构成。"""
    from services.ml_prediction_service import current_weather_reference
    guest_demo = _guest_demo_flag()
    submitted = request.method == 'POST'
    if submitted and guest_demo:
        flash('游客可预览本页。查看完整对照请使用正式账号。', 'error')
        return redirect(url_for('tools.ml_prediction'))

    service = get_ml_service()
    status = service.get_model_status()
    ready = not guest_demo and status.get('reference_available') is True
    weather = current_weather_reference(get_weather_with_cache) if submitted else None
    form_state = {'member_id': '', 'age': '', 'gender': ''}
    result = None
    error = None
    if submitted and ready and request.form.get('intent') != 'weather':
        member_id = request.form.get('member_id', '')
        member = _selected_member(member_id) if member_id else None
        if member_id and (member is None or str(member.id) != member_id):
            error = '请选择本人或名下的家人。'
        else:
            subject = member if member is not None else current_user
            age = request.form.get('age', '').strip()
            if age and (len(age) > 3 or not age.isascii() or not age.isdigit()):
                error = '请核对年龄。'
            else:
                age = int(age) if age else subject.age
                gender = request.form.get('gender') or subject.gender
                form_state = {'member_id': member_id, 'age': age if age is not None else '',
                              'gender': gender if gender in ('男', '女') else ''}
                result = service.predict_disease_risk({'age': age, 'gender': gender})
                if result.get('success') is not True:
                    error = ('请核对年龄和性别，或选择资料完整的家人。'
                             if result.get('reason') == 'profile_incomplete'
                             else '历史资料暂时无法完成核对。')
                    result = None

    return render_template(
        'ml_prediction.html', guest_demo=guest_demo, submitted=submitted,
        family_members=_tool_family_members() if ready else [], form_state=form_state,
        reference_status=status, ready=ready, weather=weather, result=result, error=error,
    )


@bp.route('/ai-qa', endpoint='ai_qa')
@login_required
def ai_qa():
    """AI问答页面"""
    models = current_app.config.get('AI_ALLOWED_MODELS', [])
    return render_template('ai_question.html', models=models, guest_demo=_guest_demo_flag())


def _week_window(meta, verified, *, review, review_crossed):
    """使用核验批次的服务器时钟。跨过本地日期、预报时限或复核时刻即需重查。"""
    from datetime import datetime, time, timedelta
    from math import ceil, floor
    from core.clinic_counts import DECISION_HOUR
    from core.heat_inputs import DAILY_LIMIT, LOCAL, parse_stamp

    day = verified.astimezone(LOCAL).date()
    midnight = datetime.combine(day + timedelta(days=1), time.min, LOCAL)
    deadline = min(midnight, parse_stamp(meta['update_time']) + DAILY_LIMIT)
    if 'expires_at' in meta:
        deadline = min(deadline, parse_stamp(meta['expires_at']))
    if review:
        decision = datetime.combine(day, time(DECISION_HOUR), LOCAL)
        if verified < decision:
            deadline = min(deadline, decision)
    return {
        'now': ceil(verified.timestamp() * 1000),
        'until': floor(deadline.timestamp() * 1000),
        'day': day.isoformat(),
        'label': (lambda t: f'{t.month}月{t.day}日 {t:%H:%M}')(deadline.astimezone(LOCAL)),
        'review_crossed': review_crossed,
    }


@bp.route('/forecast-7day', endpoint='forecast_7day')
@login_required
def forecast_7day():
    """七日天气与准备。只把公开点传给天气服务，家庭资料和机构复核均留在站内。"""
    from flask import make_response
    from core.constants import DEFAULT_CITY_LABEL
    from core.heat_inputs import LOCAL, parse_stamp
    from core.hourly_reference_points import POINTS
    from services.forecast_batches import ReviewClock, checked_batch, obtain_week, utcnow
    from services.forecast_service import (
        AIR_NOTE, DEFAULT_CLAIM_CEILING, is_clinic_reviewer, role_cards, verify_week_review,
    )
    from services.town_forecast import resolve_week_scope, town_week

    start, guest = today_local(), _guest_demo_flag()
    rows, cards, health, summary, meta = [], [], [], {}, {}
    error, code, window = None, None, None
    try:
        if any(len(request.args.getlist(k)) > 1 for k in ('point', 'location', 'review')):
            raise ValueError('ambiguous_location')
        code = resolve_week_scope(request.args.get('point'), request.args.get('location'))
    except ValueError:
        error = '地点无法核对。请选择都昌县参考点或一个乡镇驻地。'
    is_reviewer = is_clinic_reviewer() and code is None and not error
    # 带自选时刻或回放等参数的旧链接仅展示独立天气，排班复核须重新进入。
    review = (is_reviewer and request.args.get('review') == 'clinic'
              and set(request.args) <= {'point', 'location', 'review'})
    if not guest and not error:
        clock = ReviewClock() if review else None
        if review:
            clock.read()
        if code:
            rows, meta = town_week(code)
        else:
            rows, meta = obtain_week(DEFAULT_CITY_LABEL, get_qweather_forecast_with_cache,
                                     get_openmeteo_forecast_with_cache, review_clock=clock)
        if rows:
            try:
                health, summary = get_forecast_service().generate_7day_forecast(
                    rows, start_date=start,
                    context={'forecast_meta': meta, 'include_history': code is None,
                             'reference_code': code, 'clinic_review': review, 'review_clock': clock},
                )
            except Exception:
                current_app.logger.warning('七日附加估计不可用，独立核对天气')
                health, summary = [], {}
            verified = clock.read() if review else parse_stamp(utcnow())
            if verified and start == today_local() and checked_batch(rows, meta, at=verified, reference_code=code):
                if review:
                    verify_week_review(health, summary, clock)
                window = _week_window(meta, verified, review=review,
                                      review_crossed=review and bool(summary.get('review_crossed')))
                cards = build_forecast_cards(rows, health, start, summary)
        if not cards:
            meta, summary = {}, {}
            error = '暂时没有可核实的完整七天预报。请稍后重试，出门前另看当地预警。'

    location = POINTS[code].name if code else DEFAULT_CITY_LABEL
    stamp = parse_stamp(meta.get('update_time'))
    actions = role_cards([{'date': d['full_date'], 'signals': d['signals']} for d in cards]) if cards else {}
    focus = [d for d in cards if d['signals']]
    members = _tool_family_members() if not guest and current_user.role in CARE_ROLES else []
    # 七天共用同一根温度轴，用源值绘制，每天均有可读文本，禁用脚本也可以比较。
    if cards:
        low, high = min(c['temp_low'] for c in cards), max(c['temp_high'] for c in cards)
        for card in cards:
            card['offset_pct'] = round(100 * (card['temp_low'] - low + 1) / (high - low + 2), 2)
            card['range_pct'] = round(100 * (card['temp_high'] - card['temp_low']) / (high - low + 2), 2)

    # 从通过校验的地点和权限重新构造链接，绝不复制原查询串。
    refresh_point = code or ('county' if request.args.get('point') == 'county' else None)
    refresh = url_for('tools.forecast_7day', point=refresh_point, review='clinic' if review else None)
    response = make_response(render_template(
        'forecast_7day.html', current_location=location, forecast_days=cards, forecast_error=error,
        week_window=window if cards else None, week_refresh=refresh,
        forecast_meta=meta, focus=focus, role_action_cards=actions, air_quality_note=AIR_NOTE,
        update_label=stamp.astimezone(LOCAL).strftime('%m月%d日 %H:%M') if stamp else None,
        points=POINTS.values(), point=code, reference_label=location, guest_demo=guest,
        family_members=members, claim_ceiling=DEFAULT_CLAIM_CEILING, summary=summary,
        is_reviewer=is_reviewer, review=review,
    ))
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@bp.route('/chronic-risk', methods=['GET', 'POST'], endpoint='chronic_risk')
@login_required
def chronic_risk():
    """本人慢病照护清单。先分流，再按资料状况单独给出天气与群体参考。"""
    from flask import make_response
    from core.heat_inputs import LOCAL, parse_stamp
    from services.emergency_triage import screening_safety_gate
    from services.chronic_guidance import ADHERENCE, CHRONIC_FORM_LABELS, build_guidance, parse_vitals

    guest = _guest_demo_flag() or getattr(current_user, 'role', None) == 'guest'
    allowed = {'disease', 'symptom_level', 'adherence', 'sbp', 'fbg'}
    state = dict.fromkeys(allowed, '')

    def page(**options):
        response = make_response(render_template(
            'chronic_risk.html', form_state=state, diseases=CHRONIC_FORM_LABELS, guest_demo=guest,
            may_view_family=not guest and current_user.role in CARE_ROLES,
            help_options={level: screening_safety_gate({'symptom_level': level})
                          for level in ('moderate', 'severe')},
            **options,
        ))
        response.cache_control.no_store = True
        return response

    if request.method != 'POST':
        return page()
    form = request.form
    gate = screening_safety_gate(form)
    if gate:
        return page(gate=gate)
    if guest:
        return page(error='请先登录正式账号，再核对本人照护安排。')

    # 旧版症状文本、重复选项与指定他人身份的参数一律不进入模型，也不回显。
    if set(form).difference(allowed | {'csrf_token'}) or any(len(form.getlist(k)) > 1 for k in allowed):
        return page(error='请用下方选项重新填写本人情况。只需单选，无需输入症状描述。')
    for key, choices in (
        ('symptom_level', ('none', 'mild')),
        ('disease', CHRONIC_FORM_LABELS),
        ('adherence', ADHERENCE),
    ):
        value = form.get(key, '')
        if value not in choices:
            return page(error='请单选本人现在的身体感受和关注的慢病，再核对用药情况。')
        state[key] = value
    vitals = parse_vitals(form)
    if vitals is None:
        return page(error='自测值格式或范围无法核对，请检查数字、单位或暂时留空。读数明显异常时请尽快联系医生。')

    result = build_guidance(
        location=current_user.community, state=state, vitals=vitals,
        profile={'age': current_user.age, 'chronic_diseases': [CHRONIC_FORM_LABELS[state['disease']]],
                 'vitals': vitals},
        fetch=get_weather_with_cache, model_factory=get_chronic_service,
    )
    weather = result['weather']
    observation = None
    if weather['temperature'] is not None:
        observation = {
            'location': weather['location'],
            'time': parse_stamp(weather['observed_at']).astimezone(LOCAL).strftime('%m 月 %d 日 %H:%M'),
            'source': weather['data_source'], 'temperature': f"{weather['temperature']:g}",
            'has_air': weather['air_quality_available'],
        }
    return page(
        suggestions=[item['advice'] for item in result['recommendations']],
        observation=observation, scenario=result['population_reference'], hold=result['message'],
        needs_profile=result['reason'] in ('location_unknown', 'age_unknown', 'age_conflict'),
    )

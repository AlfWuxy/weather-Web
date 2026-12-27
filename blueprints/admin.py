# -*- coding: utf-8 -*-
"""Admin routes."""
import logging
from pathlib import Path
from datetime import datetime, timedelta

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from core.auth import admin_page_required
from core.extensions import db
from core.audit import log_audit
from core.db_models import Community, CoolingResource, MedicalRecord, User
from core.time_utils import utcnow
from services.admin_statistics import dashboard_statistics, record_statistics
from utils.parsers import parse_bool, parse_float, parse_int
from utils.validators import (
    sanitize_input, validate_age, validate_email, validate_gender, validate_password, validate_username
)

logger = logging.getLogger(__name__)

bp = Blueprint('admin', __name__)
COOLING_CANDIDATE_PATH = Path(__file__).resolve().parents[1] / 'data/cooling_resource_candidates.json'


def _load_cooling_candidates():
    """只读候选目录，不在预览时写入正式资源。"""
    from services.cooling_candidate_catalog import load_cooling_candidate_catalog

    return load_cooling_candidate_catalog(amap_path=COOLING_CANDIDATE_PATH)


@bp.route('/admin', endpoint='admin_dashboard')
@admin_page_required
def admin_dashboard():
    """管理员仪表板"""
    stats = dashboard_statistics(active_alert_since=utcnow() - timedelta(days=1))
    return render_template('admin_dashboard.html', **stats)


@bp.route('/admin/users', endpoint='admin_users')
@admin_page_required
def admin_users():
    """用户管理"""
    page = request.args.get('page', 1, type=int)
    users = User.query.paginate(page=page, per_page=20)
    return render_template('admin_users.html', users=users)


@bp.route('/admin/records', endpoint='admin_records')
@admin_page_required
def admin_records():
    """病历记录管理"""
    # 获取筛选参数
    search_query = request.args.get('search', '')
    department_filter = request.args.get('department', '')
    community_filter = request.args.get('community', '')
    disease_filter = request.args.get('disease', '')
    page = request.args.get('page', 1, type=int)

    log_audit(
        'records_view',
        resource_type='medical_records',
        metadata={
            'filters': {
                'search': bool(search_query),
                'department': bool(department_filter),
                'community': bool(community_filter),
                'disease': bool(disease_filter)
            },
            'page': page
        }
    )

    # 构建查询
    query = MedicalRecord.query

    # 搜索功能（姓名、姓氏）
    if search_query:
        query = query.filter(
            MedicalRecord.patient_name.like(f'%{search_query}%')
        )

    # 科室筛选
    if department_filter:
        query = query.filter(MedicalRecord.department == department_filter)

    # 社区筛选
    if community_filter:
        query = query.filter(MedicalRecord.community == community_filter)

    # 疾病筛选
    if disease_filter:
        query = query.filter(MedicalRecord.disease_category == disease_filter)

    # 排序和分页
    records = query.order_by(
        MedicalRecord.visit_time.desc()
    ).paginate(page=page, per_page=20, error_out=False)

    # 获取所有科室列表（用于下拉）
    departments = db.session.query(MedicalRecord.department).filter(
        MedicalRecord.department.isnot(None)
    ).distinct().order_by(MedicalRecord.department).all()
    departments = [d[0] for d in departments]

    # 获取所有社区列表
    communities_list = db.session.query(MedicalRecord.community).filter(
        MedicalRecord.community.isnot(None)
    ).distinct().order_by(MedicalRecord.community).all()
    communities_list = [c[0] for c in communities_list]

    # 获取所有疾病分类列表
    diseases = db.session.query(MedicalRecord.disease_category).filter(
        MedicalRecord.disease_category.isnot(None)
    ).distinct().order_by(MedicalRecord.disease_category).all()
    diseases = [d[0] for d in diseases]

    return render_template('admin_records.html',
                         records=records,
                         departments=departments,
                         communities_list=communities_list,
                         diseases=diseases,
                         search_query=search_query,
                         department_filter=department_filter,
                         community_filter=community_filter,
                         disease_filter=disease_filter)


@bp.route('/admin/communities', endpoint='admin_communities')
@admin_page_required
def admin_communities():
    """社区管理"""
    communities = Community.query.all()
    return render_template('admin_communities.html', communities=communities)


@bp.route('/admin/communities/sync-coordinates', methods=['POST'], endpoint='admin_sync_community_coordinates')
@admin_page_required
def admin_sync_community_coordinates():
    """同步社区经纬度到数据库"""
    coords_map = current_app.config.get('COMMUNITY_COORDS_GCJ', {}) or {}
    if not coords_map:
        flash('坐标映射为空，无法同步', 'error')
        return redirect(url_for('admin.admin_communities'))

    communities = Community.query.all()
    updated = 0
    missing = 0

    for comm in communities:
        coords = coords_map.get(comm.name)
        if not coords or len(coords) != 2:
            missing += 1
            continue
        longitude, latitude = coords[0], coords[1]
        changed = False
        if comm.latitude != latitude:
            comm.latitude = latitude
            changed = True
        if comm.longitude != longitude:
            comm.longitude = longitude
            changed = True
        if changed:
            updated += 1

    if updated:
        db.session.commit()
        flash(f'已同步 {updated} 个社区坐标，{missing} 个社区未匹配', 'success')
    else:
        db.session.rollback()
        flash(f'坐标已是最新或未匹配社区：{missing} 个', 'info')

    return redirect(url_for('admin.admin_communities'))


@bp.route('/admin/statistics', endpoint='admin_statistics')
@admin_page_required
def admin_statistics():
    """统计分析"""
    # 获取筛选参数
    start_date_str = request.args.get('start_date', '')
    end_date_str = request.args.get('end_date', '')
    community_filter = sanitize_input(request.args.get('community', ''), max_length=100)

    # 解析日期
    start_date = None
    end_date = None

    if start_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d')
        except ValueError as exc:
            logger.warning("开始日期解析失败，异常类型=%s", type(exc).__name__)
            start_date = None

    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d')
            end_date = end_date.replace(hour=23, minute=59, second=59)
        except ValueError as exc:
            logger.warning("结束日期解析失败，异常类型=%s", type(exc).__name__)
            end_date = None

    stats = record_statistics(start_date, end_date, community_filter)
    return render_template('admin_statistics.html', start_date_str=start_date_str,
                           end_date_str=end_date_str, community_filter=community_filter, **stats)


@bp.route('/admin/user/<int:user_id>/delete', methods=['POST'], endpoint='admin_delete_user')
@admin_page_required
def admin_delete_user(user_id):
    """删除用户"""
    user = db.get_or_404(User, user_id)
    if user.role == 'admin':
        flash('不能删除管理员账户', 'error')
        return redirect(url_for('admin.admin_users'))

    try:
        from core.db_models import ApiToken, UsageEvent
        # 凭证与账号同事务删除；历史埋点去关联，业务关联仍由外键保护。
        ApiToken.query.filter_by(user_id=user.id).delete(synchronize_session='fetch')
        UsageEvent.query.filter_by(user_id=user.id).update({'user_id': None}, synchronize_session='fetch')
        db.session.delete(user)
        db.session.commit()
        flash(f'用户 {user.username} 已删除', 'success')
    except Exception:
        db.session.rollback()
        flash('删除失败：该用户仍有关联数据，请先清理相关记录', 'error')
    return redirect(url_for('admin.admin_users'))


@bp.route('/admin/user/<int:user_id>/edit', methods=['GET', 'POST'], endpoint='admin_edit_user')
@admin_page_required
def admin_edit_user(user_id):
    """编辑用户"""
    user = db.get_or_404(User, user_id)

    if request.method == 'POST':
        # 验证用户名
        valid, result = validate_username(request.form.get('username'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_edit_user', user_id=user_id))
        username = result
        if username != user.username and User.query.filter_by(username=username).first():
            flash('用户名已存在', 'error')
            return redirect(url_for('admin.admin_edit_user', user_id=user_id))

        # 验证邮箱
        valid, result = validate_email(request.form.get('email'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_edit_user', user_id=user_id))
        email = result
        if email and email != user.email and User.query.filter_by(email=email).first():
            flash('邮箱已被注册', 'error')
            return redirect(url_for('admin.admin_edit_user', user_id=user_id))

        # 验证年龄
        valid, result = validate_age(request.form.get('age'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_edit_user', user_id=user_id))
        age = result

        # 验证性别
        valid, result = validate_gender(request.form.get('gender'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_edit_user', user_id=user_id))
        gender = result

        community = sanitize_input(request.form.get('community'), max_length=100)

        new_password = request.form.get('password')
        if new_password:
            valid, result = validate_password(new_password)
            if not valid:
                flash(result, 'error')
                return redirect(url_for('admin.admin_edit_user', user_id=user_id))
            user.set_password(result)

        role = request.form.get('role', user.role or 'user')
        if role not in ['admin', 'user', 'caregiver', 'community']:
            role = user.role or 'user'

        user.username = username
        user.email = email
        user.age = age
        user.gender = gender
        user.community = community
        user.role = role
        if 'authorized_community' in request.form:
            authorized = sanitize_input(request.form.get('authorized_community'), max_length=100) or None
            if authorized and not Community.query.filter_by(name=authorized).first():
                db.session.rollback()
                flash('授权社区不存在', 'error')
                return redirect(url_for('admin.admin_edit_user', user_id=user_id))
            user.authorized_community = authorized if role == 'community' else None
        elif role != 'community':
            user.authorized_community = None

        db.session.commit()
        flash('用户信息更新成功', 'success')
        return redirect(url_for('admin.admin_users'))

    communities = Community.query.all()
    return render_template('admin_edit_user.html', user=user, communities=communities)


@bp.route('/admin/user/add', methods=['GET', 'POST'], endpoint='admin_add_user')
@admin_page_required
def admin_add_user():
    """添加用户"""
    if request.method == 'POST':
        # 验证用户名
        valid, result = validate_username(request.form.get('username'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_add_user'))
        username = result

        # 验证密码
        valid, result = validate_password(request.form.get('password'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_add_user'))
        password = result

        # 验证邮箱
        valid, result = validate_email(request.form.get('email'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_add_user'))
        email = result

        # 验证年龄
        valid, result = validate_age(request.form.get('age'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_add_user'))
        age = result

        # 验证性别
        valid, result = validate_gender(request.form.get('gender'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('admin.admin_add_user'))
        gender = result

        community = sanitize_input(request.form.get('community'), max_length=100)
        role = request.form.get('role', 'user')
        if role not in ['admin', 'user', 'caregiver', 'community']:
            role = 'user'

        if User.query.filter_by(username=username).first():
            flash('用户名已存在', 'error')
            return redirect(url_for('admin.admin_add_user'))

        if email and User.query.filter_by(email=email).first():
            flash('邮箱已被注册', 'error')
            return redirect(url_for('admin.admin_add_user'))

        user = User(
            username=username,
            email=email,
            age=age,
            gender=gender,
            community=community,
            role=role
        )
        user.set_password(password)

        authorized = sanitize_input(request.form.get('authorized_community'), max_length=100) or None
        if authorized and not Community.query.filter_by(name=authorized).first():
            flash('授权社区不存在', 'error')
            return redirect(url_for('admin.admin_add_user'))
        user.authorized_community = authorized if role == 'community' else None

        db.session.add(user)
        db.session.commit()
        flash('用户添加成功', 'success')
        return redirect(url_for('admin.admin_users'))

    communities = Community.query.all()
    return render_template('admin_add_user.html', communities=communities)


@bp.route('/admin/community/<int:community_id>/edit', methods=['GET', 'POST'], endpoint='admin_edit_community')
@bp.route('/admin/community/add', methods=['GET', 'POST'], endpoint='admin_add_community')
@admin_page_required
def admin_community_form(community_id=None):
    """添加或编辑社区，保存时按相同口径重新计算脆弱性。"""
    editing = community_id is not None
    if editing:
        community = db.get_or_404(Community, community_id)
    else:
        community = Community(elderly_ratio=0, chronic_disease_ratio=0)

    form_action = url_for(request.endpoint, **request.view_args)
    if request.method != 'POST':
        return render_template('admin_community_form.html', community=community,
                               editing=editing, form_action=form_action)

    form = request.form
    name = sanitize_input(form.get('name'), max_length=100)
    if not name:
        flash('社区名称不能为空', 'error')
        return redirect(form_action)
    if name != community.name and Community.query.filter_by(name=name).first():
        flash('社区名称已存在', 'error')
        return redirect(form_action)

    community.name = name
    community.location = sanitize_input(form.get('location'), max_length=200)
    community.latitude = parse_float(form.get('latitude'))
    community.longitude = parse_float(form.get('longitude'))
    community.population = parse_int(form.get('population'))
    community.elderly_ratio = parse_float(form.get('elderly_ratio'), default=0)
    community.chronic_disease_ratio = parse_float(form.get('chronic_disease_ratio'), default=0)

    from services.health_risk_service import HealthRiskService
    risk = HealthRiskService().calculate_community_vulnerability_index({
        'elderly_ratio': community.elderly_ratio,
        'chronic_disease_ratio': community.chronic_disease_ratio,
        'medical_accessibility': 60,
        'env_quality_score': 70,
    })
    community.vulnerability_index = risk['vulnerability_index']
    community.risk_level = risk['risk_level']
    if not editing:
        db.session.add(community)
    db.session.commit()
    flash('社区信息更新成功' if editing else '社区添加成功', 'success')
    return redirect(url_for('admin.admin_communities'))


@bp.route('/admin/cooling', endpoint='admin_cooling_resources')
@admin_page_required
def admin_cooling_resources():
    """避暑资源管理"""
    community = sanitize_input(request.args.get('community'), max_length=100)
    query = CoolingResource.query
    if community:
        query = query.filter(CoolingResource.community_code == community)
    resources = query.order_by(
        CoolingResource.community_code,
        CoolingResource.name
    ).all()
    communities = Community.query.order_by(Community.name).all()
    return render_template(
        'admin_cooling_resources.html',
        resources=resources,
        communities=communities,
        selected_community=community or ''
    )


@bp.route('/admin/cooling/candidates', endpoint='admin_cooling_candidates')
@admin_page_required
def admin_cooling_candidates():
    """展示公开资料候选点，必须人工核验后再转录到正式资源表。"""
    payload = _load_cooling_candidates()
    return render_template(
        'admin_cooling_candidates.html',
        candidate_payload=payload,
        candidates=payload['items'],
    )


@bp.route('/admin/cooling/add', methods=['GET', 'POST'], endpoint='admin_add_cooling_resource')
@admin_page_required
def admin_add_cooling_resource():
    """添加避暑资源"""
    if request.method == 'POST':
        community_code = sanitize_input(request.form.get('community_code'), max_length=100)
        name = sanitize_input(request.form.get('name'), max_length=120)
        if not community_code or not name:
            flash('请填写社区和名称', 'error')
            return redirect(url_for('admin.admin_add_cooling_resource'))

        resource = CoolingResource(
            community_code=community_code,
            name=name,
            resource_type=sanitize_input(request.form.get('resource_type'), max_length=50),
            address_hint=sanitize_input(request.form.get('address_hint'), max_length=200),
            latitude=parse_float(request.form.get('latitude')),
            longitude=parse_float(request.form.get('longitude')),
            open_hours=sanitize_input(request.form.get('open_hours'), max_length=100),
            has_ac=parse_bool(request.form.get('has_ac'), default=False),
            is_accessible=parse_bool(request.form.get('is_accessible'), default=False),
            contact_hint=sanitize_input(request.form.get('contact_hint'), max_length=100),
            notes=sanitize_input(request.form.get('notes'), max_length=500),
            is_active=parse_bool(request.form.get('is_active'), default=False)
        )
        db.session.add(resource)
        db.session.commit()
        flash('避暑地点已添加', 'success')
        return redirect(url_for('admin.admin_cooling_resources'))

    communities = Community.query.order_by(Community.name).all()
    candidate_id = sanitize_input(request.args.get('candidate'), max_length=64)
    candidate = next((item for item in _load_cooling_candidates()['items']
                      if item.get('source_id') == candidate_id), None) if candidate_id else None
    if candidate_id and candidate is None:
        flash('候选资料已变更或不存在，请重新选择', 'warning')
        return redirect(url_for('admin.admin_cooling_candidates'))
    prefill = {}
    if candidate:
        # 当前模型没有坐标核验字段，仅预填文字，历史时段不作为当前开放时间。
        prefill = {
            'name': candidate.get('name') or '',
            'resource_type': '待核实的志愿服务' if candidate.get('public_role') == 'service_candidate' else '待核实的公共避暑地点',
            'address_hint': candidate.get('address') or '',
        }
    return render_template('admin_add_cooling_resource.html', communities=communities,
                           candidate=candidate, prefill=prefill)


@bp.route('/admin/cooling/<int:resource_id>/edit', methods=['GET', 'POST'], endpoint='admin_edit_cooling_resource')
@admin_page_required
def admin_edit_cooling_resource(resource_id):
    """编辑避暑资源"""
    resource = db.get_or_404(CoolingResource, resource_id)
    if request.method == 'POST':
        community_code = sanitize_input(request.form.get('community_code'), max_length=100)
        name = sanitize_input(request.form.get('name'), max_length=120)
        if not community_code or not name:
            flash('请填写社区和名称', 'error')
            return redirect(url_for('admin.admin_edit_cooling_resource', resource_id=resource_id))

        resource.community_code = community_code
        resource.name = name
        resource.resource_type = sanitize_input(request.form.get('resource_type'), max_length=50)
        resource.address_hint = sanitize_input(request.form.get('address_hint'), max_length=200)
        resource.latitude = parse_float(request.form.get('latitude'))
        resource.longitude = parse_float(request.form.get('longitude'))
        resource.open_hours = sanitize_input(request.form.get('open_hours'), max_length=100)
        resource.has_ac = parse_bool(request.form.get('has_ac'), default=False)
        resource.is_accessible = parse_bool(request.form.get('is_accessible'), default=False)
        resource.contact_hint = sanitize_input(request.form.get('contact_hint'), max_length=100)
        resource.notes = sanitize_input(request.form.get('notes'), max_length=500)
        resource.is_active = parse_bool(request.form.get('is_active'), default=False)

        db.session.commit()
        flash('避暑地点已更新', 'success')
        return redirect(url_for('admin.admin_cooling_resources'))

    communities = Community.query.order_by(Community.name).all()
    return render_template(
        'admin_edit_cooling_resource.html',
        resource=resource,
        communities=communities
    )

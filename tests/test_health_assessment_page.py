# -*- coding: utf-8 -*-
import json
from html.parser import HTMLParser
from unittest.mock import Mock

import pytest
from flask import template_rendered
from sqlalchemy import event

from core import notifications
from core.db_models import Community, HealthRiskAssessment, MedicalRecord, Notification, User
from core.time_utils import utcnow
from services.health_risk_service import HealthRiskService
from services.user import assessment_service
from utils.parsers import safe_json_loads


# 记录改动前各选项的文案及单独选中该项、其余四题跳过时的筛查分。
_OPTIONS = {
    'outdoor_exposure': {'low': ('低,主要在室内', 6), 'medium': ('中,约 1 到 3 小时', 11),
                         'high': ('高,超过 3 小时', 17.25)},
    'symptom_level': {'none': ('无明显不适', 11), 'mild': ('轻微', 21.5),
                      'moderate': ('中等', 32), 'severe': ('明显或严重', 39.5)},
    'hydration': {'good': ('充足', 8.75), 'normal': ('一般', 11), 'poor': ('不足', 15.05)},
    'medication_adherence': {'good': ('规律', 11), 'partial': ('偶尔漏服', 15.4), 'poor': ('经常漏服', 20)},
    'sleep_quality': {'good': ('较好', 11), 'fair': ('一般', 12.5), 'poor': ('较差', 14.5)},
}
_DEFAULTS = {'outdoor_exposure': 'medium', 'symptom_level': 'none', 'hydration': 'normal',
             'medication_adherence': 'good', 'sleep_quality': 'good'}


class _AssessmentPage(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.metric_contexts = {}
        self.radios = []
        self.labels = {}
        self.prompts = []
        self.text = []
        self.label_id = None
        self.in_legend = False
        self.in_form = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'button' and attrs.get('data-metric-context'):
            self.metric_contexts[attrs['data-metric-info']] = json.loads(attrs['data-metric-context'])
        if tag == 'form':
            self.in_form = attrs.get('id') == 'assessForm'
        elif self.in_form and tag == 'input' and attrs.get('type') == 'radio':
            self.radios.append(attrs)
        elif self.in_form and tag == 'label':
            self.label_id = attrs.get('for')
        elif self.in_form and tag == 'legend':
            self.in_legend = True

    def handle_endtag(self, tag):
        if tag == 'label':
            self.label_id = None
        elif tag == 'legend':
            self.in_legend = False
        elif tag == 'form':
            self.in_form = False

    def handle_data(self, data):
        value = data.strip()
        if not value:
            return
        self.text.append(value)
        if self.label_id:
            self.labels[self.label_id] = value
        elif self.in_legend:
            self.prompts.append(value)

    @property
    def weather_description(self):
        return self.text[self.text.index('天气参考') + 1]


def _qweather_payload():
    return {
        'temperature': 31,
        'temperature_max': 34,
        'temperature_min': 26,
        'humidity': 68,
        'pressure': 1006,
        'weather_condition': '多云',
        'wind_speed': 2.5,
        'pm25': 38,
        'aqi': 62,
        'data_source': 'QWeather',
        'is_mock': False,
        'is_demo': False,
    }


def _seed_health_assessment_user(db_session):
    db_session.add(Community(
        name='测试社区',
        population=1200,
        elderly_ratio=0.34,
        chronic_disease_ratio=0.16,
        vulnerability_index=58.0,
        risk_level='中'
    ))
    user = User.query.filter_by(username='testuser').first()
    user.age = 72
    user.gender = '男'
    user.community = '测试社区'
    user.has_chronic_disease = True
    user.chronic_diseases = json.dumps(['高血压', '慢性支气管炎'], ensure_ascii=False)
    db_session.add(MedicalRecord(
        patient_name='测试病例',
        visit_time=utcnow(),
        community='测试社区'
    ))
    db_session.commit()


def test_health_assessment_page_has_screening_controls(authenticated_client, db_session):
    _seed_health_assessment_user(db_session)

    response = authenticated_client.get('/health-assessment')
    assert response.status_code == 200

    html = response.get_data(as_text=True)
    assert '健康风险评估' in html
    assert '即时状态筛查' in html
    form = _AssessmentPage(html)
    assert form.prompts == ['今日户外暴露情况', '当前不适症状', '今天的饮水情况', '近期服药规律性', '最近睡眠质量']
    assert [(radio['name'], radio['value']) for radio in form.radios] == [
        (name, value) for name, options in _OPTIONS.items() for value in options
    ]
    assert len({radio['id'] for radio in form.radios}) == len(form.radios)
    for radio in form.radios:
        assert {'checked', 'required', 'disabled', 'hidden'}.isdisjoint(radio)
        assert 'd-none' not in radio['class'].split()
        assert form.labels[radio['id']] == _OPTIONS[radio['name']][radio['value']][0]


@pytest.fixture
def submit_screening(authenticated_client, db_session, monkeypatch):
    _seed_health_assessment_user(db_session)
    monkeypatch.setattr('services.user.assessment_service.get_weather_with_cache',
                        lambda _location: (_qweather_payload(), False))

    def submit(data):
        response = authenticated_client.post('/health-assessment', data={**data, 'csrf_token': 'test-csrf-token'})
        assert response.status_code == 302
        record = HealthRiskAssessment.query.order_by(HealthRiskAssessment.id.desc()).first()
        return json.loads(record.explain)['academic_profile']

    return submit


def test_each_rendered_choice_records_its_score_with_other_questions_skipped(authenticated_client, submit_screening):
    form = _AssessmentPage(authenticated_client.get('/health-assessment').get_data(as_text=True))
    for radio in form.radios:
        name, value = radio['name'], radio['value']
        academic = submit_screening({name: value})
        assert academic['screening'] == {**_DEFAULTS, name: value}
        assert academic['component_scores']['即时健康筛查'] == round(_OPTIONS[name][value][1], 1)
    assert HealthRiskAssessment.query.count() == 16


@pytest.mark.parametrize(('submitted', 'expected', 'score'), [
    ({}, _DEFAULTS, 11),
    ({'outdoor_exposure': 'future-code', 'hydration': '', 'old_field': 'poor'},
     _DEFAULTS, 11),
    ({'outdoor_exposure': '  HIGH  ', 'symptom_level': '<b>mild</b>', 'sleep_quality': 'fair'},
     {**_DEFAULTS, 'outdoor_exposure': 'high', 'symptom_level': 'mild', 'sleep_quality': 'fair'}, 29.2),
], ids=['skipped', 'unknown-and-legacy', 'form-cleaning'])
def test_screening_post_records_only_normalized_answers(submit_screening, submitted, expected, score):
    academic = submit_screening(submitted)
    assert academic['screening'] == expected
    assert academic['component_scores']['即时健康筛查'] == score


def test_direct_service_screening_only_recognizes_option_codes():
    service = HealthRiskService()
    answers = service._normalize_screening({
        'outdoor_exposure': '  HIGH  ', 'symptom_level': '<b>mild</b>', 'hydration': 7,
        'medication_adherence': None, 'sleep_quality': ['poor'], 'old_field': 'severe',
    })
    assert answers == {**_DEFAULTS, 'outdoor_exposure': 'high'}
    # 本方法的输入尚未归一时，原评分表对未知档位取各题最低分。
    assert service._screening_score(dict.fromkeys(_DEFAULTS, 'unknown')) == 3.75


@pytest.mark.parametrize(('enabled', 'streak', 'expected'), [
    (False, 3, []), (True, 2, ['健康风险偏高']), (True, 3, ['健康风险偏高', '高风险持续提醒']),
])
def test_assessment_commits_snapshot_before_notifying(
        app, authenticated_client, db_session, monkeypatch, enabled, streak, expected):
    owner = User.query.filter_by(username='testuser').one()
    monkeypatch.setitem(app.config, 'FEATURE_NOTIFICATIONS', enabled)
    monkeypatch.setitem(app.config, 'NOTIFICATION_ESCALATION_DAYS', 3)
    weather = {'data_source': 'QWeather', 'temperature': 0}
    result = {
        'risk_level': '高风险', 'risk_score': 88,
        'recommendations': [{'advice': '合成建议'}], 'disease_risks': {'合成指标': 0},
        'rule_version': '本次规则', 'triggered_rules': ['合成命中'],
        'weather': {'temperature': 0}, 'internal_only': '不存储',
    }
    monkeypatch.setattr(assessment_service, 'get_weather_with_cache', lambda _location: (weather, False))
    monkeypatch.setattr(HealthRiskService, 'assess_personal_weather_health_risk', lambda *_a, **_k: result)
    events = []

    def after_commit(_session):
        events.append('commit')

    def lookup(user_id):
        assert user_id == owner.id
        events.append('streak')
        return streak

    def notify(user_id, *, title, action_url, category, **_kwargs):
        assert user_id == owner.id
        assert action_url == '/health-assessment' and category == 'risk'
        events.append(title)

    monkeypatch.setattr(assessment_service, 'get_high_risk_streak', lookup)
    monkeypatch.setattr(assessment_service, 'create_notification', notify)
    session = db_session()
    event.listen(session, 'after_commit', after_commit)
    try:
        response = authenticated_client.post('/health-assessment', data={'csrf_token': 'test-csrf-token'})
    finally:
        event.remove(session, 'after_commit', after_commit)

    assert response.status_code == 302
    with authenticated_client.session_transaction() as client_session:
        assert client_session['_flashes'] == [('success', '健康风险评估完成')]
    assert [name for name in events if name not in ('commit', 'streak')] == expected
    assert events[0] == 'commit'
    assert events.count('streak') == int(enabled)
    if enabled:
        assert events.index('健康风险偏高') < events.index('streak')
    record = HealthRiskAssessment.query.filter_by(user_id=owner.id).one()
    assert (record.risk_level, record.risk_score) == ('高风险', 88)
    assert json.loads(record.weather_condition) == weather
    assert json.loads(record.recommendations) == result['recommendations']
    assert json.loads(record.disease_risks) == result['disease_risks']
    saved = json.loads(record.explain)
    assert saved['triggered_rules'] == result['triggered_rules']
    assert saved['rule_version'] == '本次规则' and saved['academic_profile']['weather'] == result['weather']
    assert 'internal_only' not in record.explain


@pytest.fixture
def post_high_risk_assessment(app, authenticated_client, monkeypatch):
    monkeypatch.setitem(app.config, 'FEATURE_NOTIFICATIONS', True)
    monkeypatch.setattr(assessment_service, 'get_weather_with_cache', lambda _: (_qweather_payload(), False))
    monkeypatch.setattr(HealthRiskService, 'assess_personal_weather_health_risk',
                        lambda *_args, **_kwargs: {'risk_score': 88, 'risk_level': '高风险'})

    def post():
        response = authenticated_client.post('/health-assessment', data={'csrf_token': 'test-csrf-token'})
        assert response.status_code == 302 and response.location == '/health-assessment'
        with authenticated_client.session_transaction() as session:
            return session['_flashes']

    return post


def test_rejected_assessment_commit_rolls_back_before_returning(
        post_high_risk_assessment, db_session, monkeypatch, caplog, request):
    # 即便断言发现请求遗漏回滚，测试登出仍需能使用会话。
    request.addfinalizer(db_session.rollback)
    db_session.connection().exec_driver_sql(
        "CREATE TRIGGER reject_assessment BEFORE INSERT ON health_risk_assessments "
        "BEGIN SELECT RAISE(ABORT, 'private-assessment-commit'); END"
    )
    db_session.commit()
    notify = Mock()
    monkeypatch.setattr(assessment_service, '_notify_after_commit', notify)

    assert post_high_risk_assessment() == [('error', '评估过程出现异常，请稍后重试。')]
    assert db_session.is_active
    assert HealthRiskAssessment.query.count() == Notification.query.count() == 0
    notify.assert_not_called()
    assert ('ERROR', '健康风险评估失败: IntegrityError') in [
        (record.levelname, record.getMessage()) for record in caplog.records
    ]
    assert 'private-assessment-commit' not in caplog.text


def test_notification_error_preserves_assessment_and_committed_notification(
        app, post_high_risk_assessment, db_session, monkeypatch, caplog):
    owner_id = User.query.filter_by(username='testuser').one().id
    notify = Mock(wraps=assessment_service.create_notification)
    monkeypatch.setattr(assessment_service, 'create_notification', notify)

    def fail_streak(user_id):
        # 第一条通知已提交，之后这条已刷入数据库但未提交的通知需要回滚。
        db_session.add(Notification(user_id=user_id, title='未提交的提醒'))
        db_session.flush()
        raise RuntimeError('private-assessment-notification')

    streak = Mock(side_effect=fail_streak)
    monkeypatch.setattr(assessment_service, 'get_high_risk_streak', streak)
    flashes = post_high_risk_assessment()

    with app.app_context():
        assert HealthRiskAssessment.query.filter_by(user_id=owner_id).one().risk_score == 88
        assert Notification.query.filter_by(user_id=owner_id).one().title == '健康风险偏高'
    assert flashes == [('warning', '评估已保存，提醒处理未能全部确认。')]
    assert Notification.query.filter_by(user_id=owner_id).one().title == '健康风险偏高'
    notify.assert_called_once()
    streak.assert_called_once_with(owner_id)
    assert ('WARNING', '评估保存后提醒处理失败: RuntimeError') in [
        (record.levelname, record.getMessage()) for record in caplog.records
    ]
    assert 'private-assessment-notification' not in caplog.text


@pytest.mark.parametrize(('schema_change', 'error_type', 'checks', 'attempts', 'saved'), [
    pytest.param("ALTER TABLE notifications RENAME COLUMN created_at TO unavailable_created_at",
                 'OperationalError', 1, [], [], id='quota-query-fails'),
    pytest.param("CREATE TRIGGER reject_notification BEFORE INSERT ON notifications "
                 "BEGIN SELECT RAISE(ABORT, 'private-notification-insert'); END",
                 'IntegrityError', 1, ['健康风险偏高'], [], id='first-insert-fails'),
    pytest.param("CREATE TRIGGER reject_escalation BEFORE INSERT ON notifications WHEN NEW.level = 'danger' "
                 "BEGIN SELECT RAISE(ABORT, 'private-notification-insert'); END",
                 'IntegrityError', 2, ['健康风险偏高', '高风险持续提醒'], ['健康风险偏高'], id='second-insert-fails'),
])
def test_notification_database_failure_warns_after_saving_assessment(
        app, post_high_risk_assessment, db_session, monkeypatch, caplog, schema_change, error_type, checks,
        attempts, saved):
    owner_id = User.query.filter_by(username='testuser').one().id
    monkeypatch.setitem(app.config, 'NOTIFICATION_ESCALATION_DAYS', 1)
    # 只修改用例专用的 SQLite。数据库按用例拒绝真实配额查询、首条通知或持续提醒的写入。
    db_session.connection().exec_driver_sql(schema_change)
    db_session.commit()
    quota = Mock(wraps=notifications._notification_daily_count)
    monkeypatch.setattr(notifications, '_notification_daily_count', quota)
    rollback = Mock(wraps=db_session.rollback)
    monkeypatch.setattr(db_session, 'rollback', rollback)
    inserted = []

    def before_insert(_mapper, _connection, row):
        inserted.append(row.title)

    event.listen(Notification, 'before_insert', before_insert)
    try:
        flashes = post_high_risk_assessment()
    finally:
        event.remove(Notification, 'before_insert', before_insert)

    assert flashes == [('warning', '评估已保存，提醒处理未能全部确认。')]
    assert db_session.is_active
    rollback.assert_called_once_with()
    assert quota.call_count == checks and inserted == attempts
    with app.app_context():
        assert HealthRiskAssessment.query.filter_by(user_id=owner_id).one().risk_score == 88
        titles = db_session.query(Notification.title).filter_by(user_id=owner_id).order_by(Notification.id).all()
        assert [row.title for row in titles] == saved
    logs = [record for record in caplog.records if record.name in (notifications.__name__, assessment_service.__name__)]
    assert [(record.levelname, record.getMessage()) for record in logs] == [
        ('WARNING', f'评估保存后提醒处理失败: {error_type}')
    ]
    assert not (logs[0].exc_info or logs[0].exc_text or logs[0].stack_info)
    assert 'private-notification-insert' not in caplog.text


def test_notification_quota_preserves_successful_assessment(app, post_high_risk_assessment, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'NOTIFICATION_MAX_DAILY', 1)
    owner_id = User.query.filter_by(username='testuser').one().id
    db_session.add(Notification(user_id=owner_id, title='当天已发送'))
    db_session.commit()

    assert post_high_risk_assessment() == [('success', '健康风险评估完成')]
    assert HealthRiskAssessment.query.filter_by(user_id=owner_id).one().risk_score == 88
    assert Notification.query.filter_by(user_id=owner_id).one().title == '当天已发送'


def test_health_assessment_post_persists_academic_payload(
    authenticated_client,
    db_session,
    monkeypatch
):
    _seed_health_assessment_user(db_session)
    monkeypatch.setattr(
        'services.user.assessment_service.get_weather_with_cache',
        lambda _location: (_qweather_payload(), False)
    )

    response = authenticated_client.post(
        '/health-assessment',
        data={
            'outdoor_exposure': 'high',
            'symptom_level': 'moderate',
            'hydration': 'poor',
            'medication_adherence': 'partial',
            'sleep_quality': 'poor',
            'csrf_token': 'test-csrf-token'
        },
        follow_redirects=True
    )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '最新评估结果' in html
    assert '评估依据' in html
    assert '风险分布' in html

    assessment = HealthRiskAssessment.query.order_by(HealthRiskAssessment.id.desc()).first()
    assert assessment is not None
    assert assessment.risk_score is not None
    assert assessment.risk_level in ['低风险', '中风险', '高风险']

    explain_payload = safe_json_loads(assessment.explain, {})
    assert 'academic_profile' in explain_payload

    academic = explain_payload['academic_profile']
    assert academic['weather']['weather_condition'] == '多云'
    assert _AssessmentPage(html).weather_description == '多云'
    assert academic['component_scores']['即时健康筛查'] == 50.2
    assert 'risk_interval' in academic
    assert 'risk_probabilities' in academic
    assert 'cap_semantics' in academic
    assert 'impact_likelihood' in academic
    assert 'model_paths' in academic
    assert len(academic['model_paths']) == 4
    page = _AssessmentPage(html)
    for path in academic['model_paths']:
        assert path['name'] in page.text
        assert f"分值 {path['score']} × 最终权重 {round(path['weight'] * 100, 1)}% = 贡献 {path['contribution']}" in page.text
    assert f"综合位置 {academic['impact_likelihood']['matrix_score']} / 16" in page.text
    assert 'fusion_breakdown' in academic
    assert abs(
        sum(path['contribution'] for path in academic['model_paths'])
        - academic['fusion_breakdown']['final_score']
    ) <= 0.2
    assert 'impact_score' in academic['impact_likelihood']
    assert 'likelihood_score' in academic['impact_likelihood']
    assert 'component_scores' in academic
    assert 'community_context' in academic
    community_context = academic['community_context']
    assert community_context['community'] == '测试社区'
    assert community_context['source'] == 'community_table'
    assert community_context['vulnerability_source'] == 'community_table'
    assert community_context['vulnerability_index'] == 58.0
    assert community_context['cases_30d'] == 1
    assert community_context['burden_available'] is True
    assert community_context['burden_per_1000'] == pytest.approx(0.833, abs=0.001)
    assert community_context['imputed'] is False
    assert '所在社区的参考情况' in html
    assert '社区资料' in html
    assert '社区脆弱性' in html
    assert '1 条' in html
    assert '0.833 条 / 千人' in html
    assert '路径 C' not in html
    assert '代理值' not in html
    assert 'methodology' in academic
    assert len(academic['methodology']) >= 4

    disease_risks = safe_json_loads(assessment.disease_risks, {})
    assert isinstance(disease_risks, dict)


@pytest.mark.parametrize(
    'weather_data',
    [
        {
            'temperature': 37,
            'humidity': 70,
            'data_source': 'Demo',
            'is_demo': True,
        },
        {
            'temperature': 30,
            'humidity': 70,
            'data_source': 'Mock',
            'is_mock': True,
        },
        {
            'temperature': 30,
            'humidity': 70,
            'data_source': 'LocalFallback',
        },
        {
            'temperature': None,
            'humidity': 70,
            'data_source': 'QWeather',
        },
        {'temperature': True, 'data_source': 'QWeather'},
        {'temperature': 'inf', 'data_source': 'QWeather'},
        {'temperature': 0, 'humidity': 'nan', 'data_source': 'QWeather'},
    ],
    ids=['demo', 'mock', 'non-qweather', 'missing-temperature', 'boolean', 'infinity', 'nan-humidity']
)
def test_health_assessment_post_waits_for_real_weather_without_side_effects(
    authenticated_client,
    db_session,
    app,
    monkeypatch,
    weather_data
):
    _seed_health_assessment_user(db_session)
    app.config['FEATURE_NOTIFICATIONS'] = True
    monkeypatch.setattr(
        'services.user.assessment_service.get_weather_with_cache',
        lambda _location: (weather_data, False)
    )

    def unexpected_assessment(*_args, **_kwargs):
        raise AssertionError('无效天气不应进入评估服务')

    def unexpected_notification(*_args, **_kwargs):
        raise AssertionError('无效天气不应发送通知')

    monkeypatch.setattr(
        'services.health_risk_service.HealthRiskService.assess_personal_weather_health_risk',
        unexpected_assessment
    )
    monkeypatch.setattr(
        'services.user.assessment_service.create_notification',
        unexpected_notification
    )

    response = authenticated_client.post(
        '/health-assessment',
        data={
            'outdoor_exposure': 'medium',
            'symptom_level': 'none',
            'hydration': 'normal',
            'medication_adherence': 'good',
            'sleep_quality': 'good',
            'csrf_token': 'test-csrf-token'
        },
        follow_redirects=True
    )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '天气正在更新，本次评估暂未完成' in html
    assert '未保存记录' not in html
    assert HealthRiskAssessment.query.count() == 0


def test_community_context_marks_default_vi_and_unavailable_burden(db_session):
    db_session.add(Community(
        name='人口缺失社区',
        population=None,
        elderly_ratio=0.25,
        chronic_disease_ratio=0.12,
        vulnerability_index=None,
        risk_level=None
    ))
    db_session.commit()

    service = HealthRiskService()
    missing_community = service._build_community_context('')
    assert missing_community['source'] == 'user_profile_missing'
    assert missing_community['vulnerability_source'] == 'default_proxy'
    assert missing_community['burden_available'] is False
    assert missing_community['cases_30d'] is None
    assert missing_community['burden_per_1000'] is None
    assert missing_community['imputed_fields'] == ['vulnerability_index', 'burden_score']

    missing_population = service._build_community_context('人口缺失社区')
    assert missing_population['source'] == 'community_table'
    assert missing_population['vulnerability_source'] == 'default_proxy'
    assert missing_population['vulnerability_index'] == 45.0
    assert missing_population['population_available'] is False
    assert missing_population['population_source'] == 'missing'
    assert missing_population['cases_30d'] == 0
    assert missing_population['burden_available'] is False
    assert missing_population['burden_per_1000'] is None
    assert missing_population['burden_source'] == 'unavailable_missing_population'
    assert set(missing_population['imputed_fields']) == {
        'population',
        'vulnerability_index',
        'burden_score'
    }
    assert any('每千人负担无法计算' in item for item in missing_population['warnings'])


def test_legacy_assessment_without_matrix_does_not_render_false_low_bucket(
    authenticated_client,
    db_session
):
    _seed_health_assessment_user(db_session)
    user = User.query.filter_by(username='testuser').first()
    db_session.add(HealthRiskAssessment(
        user_id=user.id,
        assessment_date=utcnow(),
        weather_condition=json.dumps({'temperature': 30}, ensure_ascii=False),
        risk_score=52,
        risk_level='中风险',
        disease_risks='{}',
        recommendations='[]',
        explain=json.dumps({'academic_profile': {}}, ensure_ascii=False),
    ))
    db_session.commit()

    response = authenticated_client.get('/health-assessment')

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '这条历史记录没有完整的评估依据' in html
    assert '影响程度：<strong>--</strong>' in html
    assert '发生可能性：<strong>--</strong>' in html
    assert '综合位置 -- / 16' in html
    assert '影响程度：<strong>low</strong>' not in html


def test_stored_weather_description_uses_only_the_assessment_snapshot(authenticated_client, db_session, monkeypatch):
    def unexpected_weather(_location):
        pytest.fail('历史评估页面不应读取当前天气')

    monkeypatch.setattr('services.user.assessment_service.get_weather_with_cache', unexpected_weather)
    user = User.query.filter_by(username='testuser').one()
    record = HealthRiskAssessment(
        user_id=user.id, risk_score=52, risk_level='中风险', recommendations='[]',
        weather_condition=json.dumps({'weather_condition': '合成原始天气'}, ensure_ascii=False),
    )
    db_session.add(record)
    missing = '本次评估摘要缺少天气状况'
    zero_measurements = {'academic_profile': {'weather': {'temperature': 0, 'humidity': 0}}}
    cases = [
        ({'academic_profile': {'weather': {'condition': '兼容字段小雨'}}}, '兼容字段小雨'),
        ({'academic_profile': {'weather': {'weather_condition': ' 合成晴 ', 'condition': '合成阴'}}}, '合成晴'),
        ({'academic_profile': {'weather': {'weather_condition': '未知', 'condition': '合成阴'}}}, '未知'),
        ({'academic_profile': {'weather': {'weather_condition': '  ', 'condition': ' 合成阴 '}}}, '合成阴'),
        ({'academic_profile': {'weather': {'weather_condition': False, 'condition': '合成小雨'}}}, '合成小雨'),
        ({'academic_profile': {'weather': {'weather_condition': [], 'condition': True}}}, missing),
        ({'academic_profile': {'weather': {'weather_condition': None, 'condition': '  '}}}, missing),
        (zero_measurements, missing),
        ({'academic_profile': {'weather': []}}, missing),
        ({'academic_profile': {'weather': None}}, missing),
        ({'academic_profile': None}, missing),
        ({'academic_profile': ['受损数据']}, missing),
        ({'explain': {}}, missing),
        (['受损数据'], missing),
        ('{"academic_profile":', missing),
        (None, missing),
    ]
    for explain, expected in cases:
        # 结构化样例按实际格式编码，截断的 JSON 与数据库空值原样写入。
        record.explain = json.dumps(explain, ensure_ascii=False) if isinstance(explain, (dict, list)) else explain
        db_session.commit()
        response = authenticated_client.get('/health-assessment')
        assert response.status_code == 200
        page = _AssessmentPage(response.get_data(as_text=True))
        assert page.weather_description == expected, explain
        assert '合成原始天气' not in page.text
        if explain is zero_measurements:
            assert '温度 0°C / 湿度 0%' in page.text


def test_guest_weather_description_reads_its_temporary_assessment(client, db_session, monkeypatch):
    assert client.get('/guest').status_code == 302
    assert client.get('/health-assessment').status_code == 200
    with client.session_transaction() as session:
        token = session['_csrf_token']
    monkeypatch.setattr('services.user.assessment_service.get_weather_with_cache',
                        lambda _location: ({**_qweather_payload(), 'weather_condition': '合成阵雨'}, False))
    posted = client.post('/health-assessment', data={'csrf_token': token})
    assert posted.status_code == 302
    assert HealthRiskAssessment.query.count() == 0
    monkeypatch.setattr('services.user.assessment_service.get_weather_with_cache',
                        lambda _location: pytest.fail('游客查看已保存的评估不应再取天气'))
    response = client.get('/health-assessment')
    assert response.status_code == 200
    page = _AssessmentPage(response.get_data(as_text=True))
    assert page.weather_description == '合成阵雨'
    assert '温度 31.0°C / 湿度 68.0%' in page.text


def test_saved_scores_only_display_values_in_the_model_range(authenticated_client, db_session):
    user = User.query.filter_by(username='testuser').one()
    record = HealthRiskAssessment(user_id=user.id, risk_level='已存等级')
    db_session.add(record)
    for score, expected in [(None, '--'), (-1, '--'), (101, '--'), (float('inf'), '--'),
                            (0, '0.0'), (100, '100.0'), (65.49, '65.5')]:
        record.risk_score = score
        db_session.commit()
        response = authenticated_client.get('/health-assessment')
        assert response.status_code == 200
        page = _AssessmentPage(response.get_data(as_text=True))
        assert '已存等级' in page.text and f'风险得分 {expected}' in page.text


def test_assessment_weather_numbers_preserve_valid_display(authenticated_client, db_session):
    user = User.query.filter_by(username='testuser').one()
    record = HealthRiskAssessment(user_id=user.id, risk_score=52, risk_level='中风险', recommendations='[]')
    db_session.add(record)
    cases = [
        (None, True, '--', '--'), (False, '非数字', '--', '--'),
        (float('nan'), float('inf'), '--', '--'), ('-Infinity', 'NaN', '--', '--'),
        ([], {'value': 40}, '--', '--'),
        (0, 0.0, '0', '0.0'), (-12.3456789, 43.25789, '-12.3456789', '43.25789'),
        ('-02.5000', '4.0e1', '-02.5000', '4.0e1'), ('0', '0.00', '0', '0.00'),
    ]
    for temperature, humidity, expected_temp, expected_humidity in cases:
        weather = {'weather_condition': '合成天气', 'temperature': temperature, 'humidity': humidity}
        record.explain = json.dumps({'academic_profile': {'weather': weather}}, ensure_ascii=False)
        db_session.commit()
        response = authenticated_client.get('/health-assessment')
        assert response.status_code == 200
        page = _AssessmentPage(response.get_data(as_text=True))
        assert f'温度 {expected_temp}°C / 湿度 {expected_humidity}%' in page.text, weather


def test_assessment_get_only_decodes_the_saved_academic_input(authenticated_client, db_session, monkeypatch):
    from services import assessment_summary

    explanation = json.dumps({'academic_profile': {'weather': {'weather_condition': '合成晴'}}}, ensure_ascii=False)
    diseases = '{"synthetic_marker":42}'
    user = User.query.filter_by(username='testuser').one()
    record = HealthRiskAssessment(user_id=user.id, risk_score=52, risk_level='中风险', recommendations='[]',
                                  explain=explanation, disease_risks=diseases)
    db_session.add(record)
    db_session.commit()
    decoded = []
    contexts = []

    def capture_decode(value, default):
        decoded.append(value)
        return safe_json_loads(value, default)

    def capture_template(_sender, template, context, **_kwargs):
        if template.name == 'health_assessment.html':
            contexts.append(context)

    monkeypatch.setattr(assessment_summary, 'safe_json_loads', capture_decode)
    with template_rendered.connected_to(capture_template, authenticated_client.application):
        response = authenticated_client.get('/health-assessment')
    assert response.status_code == 200
    assert decoded == [explanation]
    assert len(contexts) == 1
    view = contexts[0]['assessment']
    assert view['weather']['weather_condition'] == '合成晴'
    assert 'explain' not in view and 'disease_risks' not in view
    assert view['recommendations'] == []
    assert 'assessment_academic' not in contexts[0]
    assert {'assessment_explain', 'assessment_disease_risks'}.isdisjoint(contexts[0])
    db_session.refresh(record)
    assert (record.explain, record.disease_risks) == (explanation, diseases)


@pytest.fixture
def render_saved_assessment(authenticated_client, db_session):
    user = User.query.filter_by(username='testuser').one()
    record = HealthRiskAssessment(user_id=user.id, risk_score=52, risk_level='中风险')
    db_session.add(record)

    def render(academic, recommendations=()):
        saved = json.dumps({'academic_profile': academic}, ensure_ascii=False)
        advice = json.dumps(recommendations, ensure_ascii=False)
        record.explain, record.recommendations = saved, advice
        db_session.commit()
        response = authenticated_client.get('/health-assessment')
        assert response.status_code == 200
        db_session.refresh(record)
        assert (record.explain, record.recommendations) == (saved, advice)
        return _AssessmentPage(response.get_data(as_text=True))

    return render


@pytest.mark.parametrize(('section', 'broken'), [
    ('risk_interval', None), ('fusion_breakdown', []), ('impact_likelihood', '坏形状'),
    ('community_context', False), ('model_paths', [None]), ('model_paths', {'name': '误作路径'}),
])
def test_damaged_assessment_section_preserves_saved_weather(render_saved_assessment, section, broken):
    academic = {'weather': {'condition': '合成小雨'}, section: broken}
    page = render_saved_assessment(academic)
    assert page.weather_description == '合成小雨'
    assert '暂时没有更多评估依据。' in page.text
    assert '综合位置 -- / 16' in page.text


def test_partial_assessment_shows_only_usable_values(render_saved_assessment):
    academic = {
        'risk_interval': {'low': '0.00', 'high': [], 'label': '  '},
        'fusion_breakdown': {'path_fused_score': None, 'chronic_overall_score': 0,
                             'contribution_total': '3.00', 'final_score': False},
        'impact_likelihood': {'impact_bucket': ' medium ', 'impact_score': 0, 'likelihood_bucket': {},
                              'likelihood_score': 'Infinity', 'matrix_score': '   '},
        'community_context': {'community': ' 合成社区 ', 'source': 'community_table', 'cases_30d': 0,
                              'vulnerability_index': False, 'vulnerability_level': {},
                              'burden_per_1000': '0.000', 'warnings': [None, '   ']},
        'model_paths': [None, False, ['坏形状'], {}, {'weight': '  '},
                        {'name': ' 合成有效路径 ', 'score': '04.20', 'weight': '0.25', 'contribution': 0},
                        {'name': '合成缺权重', 'score': {}, 'weight': False},
                        {'name': '合成零权重', 'score': 0, 'weight': 0.0, 'contribution': '0.00'},
                        {'name': '合成整数权重', 'weight': 1}],
    }

    page = render_saved_assessment(academic)
    assert page.metric_contexts['personal_health_score'] == {
        '最终分': 52.0, 'A/B/C融合分': '--', '慢病专项分': 0,
        '区间下界': '0.00', '区间上界': '--', '不确定性': '--',
    }
    assert page.metric_contexts['personal_impact_likelihood'] == {
        'Impact连续分': 0, 'Likelihood原始分': '--', '确定性修正': '--',
        'Likelihood修正后': '--', '矩阵得分': '--',
    }
    assert page.text[page.text.index('影响程度：') + 1] == 'medium'
    assert page.text[page.text.index('发生可能性：') + 1] == '--'
    assert '综合位置 -- / 16' in page.text
    assert '0 条' in page.text and '0.000 条 / 千人' in page.text
    assert '合成社区' in page.text and '数据说明' not in page.text
    assert [item for item in page.text if item.startswith('分值 ')] == [
        '分值 04.20 × 最终权重 25.0% = 贡献 0',
        '分值 -- × 最终权重 -- = 贡献 --',
        '分值 0 × 最终权重 0.0% = 贡献 0.00',
        '分值 -- × 最终权重 100% = 贡献 --',
    ]
    assert '3.00 → 最终 --' in page.text


def test_saved_fusion_totals_survive_damaged_path_rows(render_saved_assessment):
    page = render_saved_assessment({
        'model_paths': [None, {'weight': 'NaN'}],
        'fusion_breakdown': {'contribution_total': 0, 'final_score': '0.00'},
    })
    assert '0 → 最终 0.00' in page.text
    assert not any(item.startswith('分值 ') for item in page.text)


def test_saved_community_burden_respects_recorded_availability(render_saved_assessment):
    for flag, burden, expected in [
        (True, 0, '0 条 / 千人'), (None, '0.50', '0.50 条 / 千人'),
        (False, 3, '资料不足'), ('false', 3, '资料不足'), (True, 'NaN', '资料不足'),
    ]:
        page = render_saved_assessment({'community_context': {'burden_available': flag, 'burden_per_1000': burden}})
        assert page.text[page.text.index('近 30 日就诊情况') + 1] == expected


def test_saved_recommendations_keep_four_usable_items_and_bounded_decoding(render_saved_assessment):
    for broken in ({'advice': '误作建议'}, '误作建议', 1, [None, {}, ' '],
                   ['过长' * 6000], ['不应显示', [[[[['嵌套过深']]]]]]):
        assert '本次评估暂无额外建议,请继续保持日常观察。' in render_saved_assessment({}, broken).text

    mixed = [None, '   ', {}, {'advice': False, 'description': ' 旧版说明 '}, ' 旧版文字 ',
             {'advice': '首选建议', 'description': '忽略说明'}, {'advice': [], 'category': '旧版分类'},
             '第五条建议']
    page = render_saved_assessment({}, mixed)
    start = page.text.index('建议行动') + 1
    assert page.text[start:start + 4] == ['旧版说明', '旧版文字', '首选建议', '旧版分类']
    assert '第五条建议' not in page.text


def test_invalid_unicode_in_json_does_not_hide_valid_assessment_fields(authenticated_client, db_session):
    user = User.query.filter_by(username='testuser').one()
    weather = {'weather_condition': '\ud800', 'condition': '旧版有效天气'}
    db_session.add(HealthRiskAssessment(
        user_id=user.id, risk_level=' ', risk_score=0,
        explain=json.dumps({'academic_profile': {'weather': weather}}),
        recommendations=json.dumps(['\udfff', {'advice': '有效建议'}]),
    ))
    db_session.commit()
    response = authenticated_client.get('/health-assessment')
    assert response.status_code == 200
    page = _AssessmentPage(response.get_data(as_text=True))
    assert page.weather_description == '旧版有效天气'
    assert '有效建议' in page.text and '待评估' in page.text

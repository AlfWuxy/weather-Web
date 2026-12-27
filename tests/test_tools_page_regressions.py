# -*- coding: utf-8 -*-
"""工具页与用户端导航回归测试。"""

from core.time_utils import utcnow


def _production_weather(**overrides):
    """生成通过生产与空气质量门的实时和风天气。"""
    payload = {
        'temperature': 30,
        'temperature_max': 34,
        'temperature_min': 24,
        'humidity': 66,
        'pressure': 1004,
        'weather_condition': '多云',
        'wind_speed': 2.2,
        'aqi': 42,
        'pm25': 18,
        'air_quality_available': True,
        'data_source': 'QWeather',
        'observed_at': utcnow().isoformat(),
        'air_observed_at': utcnow().isoformat(),
        'quality_version': 1,
        'is_mock': False,
    }
    payload.update(overrides)
    return payload


def _login_as(client, user_id: int, csrf_token='test-csrf-token'):
    from core.db_models import User
    from core.extensions import db

    user = db.session.get(User, user_id)
    assert user is not None
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True
        session['_csrf_token'] = csrf_token


def _create_user(db_session, username='tooluser', role='user'):
    from core.db_models import User

    user = User(username=username, role=role)
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    return user


def test_forecast_page_without_health_risk_omits_chartjs(client, db_session):
    user = _create_user(db_session, username='forecast_user')
    _login_as(client, user.id)

    response = client.get('/forecast-7day')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'id="forecastChart"' not in body
    assert '/static/vendor/chartjs/chart.umd.min.js' not in body


def test_forecast_page_uses_qweather_only_data(client, db_session, monkeypatch):
    from week_inputs import week, use_week
    user = _create_user(db_session, username='forecast_qweather_user')
    _login_as(client, user.id)
    rows, meta = week()
    use_week(monkeypatch, rows, meta)
    response = client.get('/forecast-7day?location=都昌')
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'QWeather · 更新于' in body
    assert 'value="county" selected' in body
    assert body.count('class="wp-track"') == 7
    assert '预报最低 0°C' in body and '34.99°' in body
    assert '暴露参考' in body
    assert '/static/vendor/chartjs/chart.umd.min.js' not in body


def test_forecast_page_qweather_failure_does_not_render_demo_heat(client, db_session, monkeypatch):
    user = _create_user(db_session, username='forecast_qweather_fail_user')
    _login_as(client, user.id)
    for source in ('qweather', 'openmeteo'):
        monkeypatch.setattr(f'blueprints.tools.get_{source}_forecast_with_cache',
                            lambda *_a, **_k: ([], False, {'error': 'unavailable'}))
    response = client.get('/forecast-7day?location=都昌')
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert '7 天预报正在更新' in body and '单独查 48 小时' in body
    assert 'data-day=' not in body and '预报最低' not in body and '预报最高' not in body


def test_forecast_api_default_uses_qweather_only_data(client, db_session, monkeypatch):
    from week_inputs import week, use_week
    user = _create_user(db_session, username='forecast_api_qweather_user')
    _login_as(client, user.id)
    rows, meta = week()
    use_week(monkeypatch, rows, meta, module='services.api_service')
    for endpoint in ('/api/v1/forecast/7day', '/api/forecast/7day'):
        response = client.post(endpoint, json={'city':'都昌'}, headers={'X-CSRF-Token': 'test-csrf-token'})
        payload = response.get_json()
        assert response.status_code == 200 and response.cache_control.no_store
        assert payload['success'] and payload['data_source'] == 'QWeather'
        assert payload['location'] == '都昌县' and payload['scenario'] is False
        assert [d['date'] for d in payload['forecasts']] == [d['date'] for d in rows]
        assert payload['update_time'] == meta['update_time']
        for i, day in enumerate(payload['forecasts']):
            assert day['horizon_day'] == f'H{i}' and day['lead_day'] == i
            assert day['temperature']['corrected'] == rows[i]['temperature_mean']
            assert day['composite_exposure']['inputs']['pm25']['used_value'] is None
            assert day['risk_score'] is not None and day['probability_high_visits'] is None
        assert payload['forecasts'][0]['temperature']['low'] == 0
        assert payload['forecasts'][2]['signals'] == [{'code': 'rain', 'text': '预报降水 0.5 毫米'}]


def test_comprehensive_alert_rejects_mock_current_weather(client, db_session, monkeypatch):
    user = _create_user(db_session, username='alert_mock_weather_user')
    _login_as(client, user.id)

    monkeypatch.setattr(
        'services.api_service.get_weather_with_cache',
        lambda location: ({'temperature': 36, 'is_mock': True}, False),
        raising=False,
    )

    with client.session_transaction() as session:
        session['_csrf_token'] = 'alert-csrf'

    response = client.post(
        '/api/alert/comprehensive',
        json={'city': '都昌'},
        headers={'X-CSRF-Token': 'alert-csrf'},
    )

    assert response.status_code == 503
    payload = response.get_json()
    assert payload['error'] == 'weather_unavailable'


def test_comprehensive_alert_rejects_incomplete_qweather_forecast(client, db_session, monkeypatch):
    import hashlib
    from core.time_utils import today_local

    site = hashlib.sha256(b'116.20,29.27').hexdigest()
    user = _create_user(db_session, username='alert_incomplete_forecast_user')
    _login_as(client, user.id)

    monkeypatch.setattr(
        'services.api_service.get_weather_with_cache',
        lambda location: (_production_weather(temperature=24, aqi=35, pm25=12, location='都昌县', weather_point_hash=site,
                                              aqi_standard='cn-mee', wind_speed_unit='m/s',
                                              temperature_range_source='daily', temperature_estimated=False,
                                              temperature_range_date=today_local().isoformat(),
                                              temperature_range_updated_at=utcnow().isoformat()), False),
        raising=False,
    )
    monkeypatch.setattr(
        'services.api_service.get_qweather_forecast_with_cache',
        lambda location, days=7: ([], False, {'error': 'qweather_unavailable'}),
        raising=False,
    )

    with client.session_transaction() as session:
        session['_csrf_token'] = 'alert-csrf'

    response = client.post(
        '/api/alert/comprehensive',
        json={'city': '都昌'},
        headers={'X-CSRF-Token': 'alert-csrf'},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload['partial'] and payload['estimate_status'] == 'forecast_data_incomplete'
    assert payload['alert']['level'] is None and payload['current_weather']['temperature'] == 24


def test_comprehensive_alert_uses_qweather_forecast_with_today_start(client, db_session, monkeypatch):
    import hashlib
    from datetime import timedelta

    from core.time_utils import today_local

    user = _create_user(db_session, username='alert_qweather_user')
    _login_as(client, user.id)
    start = today_local()
    point = '116.20,29.27'
    site = hashlib.sha256(point.encode()).hexdigest()
    stamp = (utcnow() - timedelta(minutes=1)).isoformat()
    batch = {'forecast_point_hash': site, 'update_time_kind': 'provider'}
    meta = {'source': 'QWeather', 'location_code': point, 'update_time': stamp, **batch}
    qweather_days = [
        {
            'date': (start + timedelta(days=idx)).strftime('%Y-%m-%d'), 'update_time': stamp,
            **batch, 'temperature_max': 25 + idx, 'temperature_unit': '°C',
            'temperature_min': 15 + idx,
            'temperature_mean': 20 + idx,
            'condition': '多云',
            'humidity': 66,
            'aqi': 38,
            'wind_speed': 2.5,
            'data_source': 'QWeather',
            'is_mock': False,
        }
        for idx in range(7)
    ]
    captured = {}

    from services.forecast_service import ForecastService

    class RecordedForecastService(ForecastService):
        def generate_7day_forecast(self, forecast_temps, start_date=None, context=None):
            captured['forecast_temps'] = forecast_temps
            captured['start_date'] = start_date
            captured['context'] = context
            return super().generate_7day_forecast(forecast_temps, start_date, context)

    monkeypatch.setattr(
        'services.api_service.get_weather_with_cache',
        lambda location: (_production_weather(temperature=24, aqi=38, pm25=14, location='都昌县', weather_point_hash=site,
                                              aqi_standard='cn-mee', wind_speed_unit='m/s',
                                              temperature_range_source='daily', temperature_estimated=False,
                                              temperature_range_date=today_local().isoformat(),
                                              temperature_range_updated_at=utcnow().isoformat()), False),
        raising=False,
    )
    monkeypatch.setattr(
        'services.api_service.get_qweather_forecast_with_cache',
        lambda location, days=7: (qweather_days, False, meta),
        raising=False,
    )
    monkeypatch.setattr('services.forecast_service.get_forecast_service', lambda: RecordedForecastService())

    with client.session_transaction() as session:
        session['_csrf_token'] = 'alert-csrf'

    response = client.post(
        '/api/alert/comprehensive',
        json={'city': '都昌'},
        headers={'X-CSRF-Token': 'alert-csrf'},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload['success'] is True
    assert payload['alert']['level'] is None and payload['alert']['rr'] is None
    assert payload['estimate_status'] == 'weather_reference_only'
    assert len(payload['forecast_summary']['days']) == 7 and payload['recommendations']
    assert captured['forecast_temps'] == qweather_days
    assert captured['start_date'] == start
    assert captured['context'] == {'forecast_meta': meta}


def test_authenticated_nav_uses_desktop_mega_menu(client, db_session):
    user = _create_user(db_session, username='nav_user')
    _login_as(client, user.id)

    response = client.get('/dashboard')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'id="appMegaMenu"' in body
    assert 'data-nav-more-trigger="desktop"' in body
    assert '健康关注线索' in body
    assert 'AI 提问' in body
    assert '健康评估' in body
    assert '家人档案' in body


class _ReviewedVisitStub:
    def __init__(self):
        self.profiles = []

    def get_model_status(self):
        return {'reference_available': True, 'reference_date': '2025-02-12', 'reference_hour': 8}

    def predict_disease_risk(self, user_info):
        from services.ml_prediction_service import CATEGORIES, ML_DISCLAIMER
        self.profiles.append(user_info)
        return {
            'success': True, 'reference_date': '2025-02-12', 'reference_hour': 8, 'source': 'Open-Meteo',
            'predictions': [{'disease': name, 'probability': value}
                            for name, value in zip(CATEGORIES, [0.812, 0.188] + [0.] * 11)],
            'disclaimer': ML_DISCLAIMER,
        }


def test_ml_prediction_post_renders_result_and_preserves_form(client, db_session, monkeypatch):
    from config import DEFAULT_LOCATION
    from core.weather_evidence import point_hash

    user = _create_user(db_session, username='ml_user')
    _login_as(client, user.id)
    service = _ReviewedVisitStub()
    locations = []

    def weather(point):
        locations.append(point)
        return _production_weather(temperature=31, humidity=68, weather_point_hash=point_hash(DEFAULT_LOCATION)), False

    monkeypatch.setattr('blueprints.tools.get_weather_with_cache', weather)
    monkeypatch.setattr('blueprints.tools.get_ml_service', lambda: service)
    response = client.post('/ml-prediction', data={
        'location': '未登记的地点', 'age': '72', 'gender': '女', 'chronic': ['高血压', '糖尿病'],
        'csrf_token': 'test-csrf-token',
    })
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '13 类中的模型权重' in body and '81.2%' in body
    assert 'data-metric-context=' in body and '2025-02-12' in body and '高血压' in body
    assert 'value="72"' in body and '31°C' in body and 'name="chronic"' not in body
    assert '慢病与用药信息不参与对照' in body and '个人患病概率' in body
    assert '本次天气调整关注分' not in body and '81.2/100' not in body
    assert locations == ['都昌县'] and '未登记的地点' not in body
    assert service.profiles == [{'age': 72, 'gender': '女'}]


def test_ml_prediction_selected_member_uses_age_and_gender_only(client, db_session, monkeypatch):
    import json
    from core.db_models import FamilyMember

    user = _create_user(db_session, username='ml_member_user')
    other = _create_user(db_session, username='ml_other')
    member = FamilyMember(user_id=user.id, name='母亲', relation='母亲', age=74, gender='女',
                          chronic_diseases=json.dumps(['慢性阻塞性肺病', '脑卒中史'], ensure_ascii=False))
    foreign = FamilyMember(user_id=other.id, name='另一个对象', relation='父亲', age=66, gender='男')
    db_session.add_all([member, foreign])
    db_session.commit()
    _login_as(client, user.id)
    service = _ReviewedVisitStub()
    monkeypatch.setattr('blueprints.tools.get_weather_with_cache', lambda _loc: ({}, False))
    monkeypatch.setattr('blueprints.tools.get_ml_service', lambda: service)
    data = {'member_id': str(member.id), 'age': '', 'csrf_token': 'test-csrf-token'}
    body = client.post('/ml-prediction', data=data).get_data(as_text=True)
    assert 'value="74"' in body and f'<option value="{member.id}" selected>' in body
    assert 'name="chronic"' not in body and '另一个对象' not in body
    assert '当前天气资料不足' in body and '13 类中的模型权重' in body
    for invalid in (str(foreign.id), 'not-id', '0'):
        rejected = client.post('/ml-prediction', data=dict(data, member_id=invalid)).get_data(as_text=True)
        assert '请选择本人或名下的家人' in rejected
        assert '13 类中的模型权重' not in rejected and '另一个对象' not in rejected
    assert service.profiles == [{'age': 74, 'gender': '女'}]


def test_chronic_risk_post_no_longer_returns_405(client, db_session, monkeypatch):
    from core.weather_evidence import point_hash

    user = _create_user(db_session, username='chronic_user')
    user.age, user.community = 71, '都昌县'
    db_session.commit()
    _login_as(client, user.id)
    captured = {}

    class FakeChronicService:
        def predict_individual_risk(self, user_info, weather_data, target_diseases=None):
            captured['user_info'] = user_info
            return {
                'status': 'ok',
                'overall_risk': {'score': 87.3, 'level': '高风险'},
                'disease_risks': {
                    'cardiovascular': {
                        'dlnm_calculation_branch': 'trained_model',
                        'is_cases_60plus_aligned': True,
                        'outcome_scope': 'cases_60plus_dedup',
                        'raw_dlnm_rr': 1.2, 'personal_rr': 2.643, 'vital_adjustment': 8,
                    },
                },
                'recommendations': [{'advice': '本周内复诊'}],
            }

    monkeypatch.setattr(
        'blueprints.tools.get_weather_with_cache',
        lambda _location: (_production_weather(
            temperature=32, humidity=70,
            weather_point_hash=point_hash(client.application.config.get('QWEATHER_CANONICAL_LOCATION')
                                          or client.application.config.get('DEFAULT_LOCATION')),
        ), False),
    )
    monkeypatch.setattr('blueprints.tools.get_chronic_service', lambda: FakeChronicService())

    response = client.post(
        '/chronic-risk',
        data={
            'disease': 'hypertension',
            'sbp': '142',
            'fbg': '7.8',
            'adherence': 'loose',
            'symptom_level': 'mild',
            'csrf_token': 'test-csrf-token',
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '今天先核对这些事' in body
    assert '漏服或中断用药' in body and '核对测量时间和单位' in body
    assert '60 岁及以上去重就诊记录' in body and '>1.20<' in body
    assert '不能用来判断个人病情或发病概率' in body
    for word in ('综合风险评分', 'Personal RR', '生命体征修正', '2.643', '本周内复诊'):
        assert word not in body
    assert captured['user_info']['vitals'] == {'sbp': 142.0, 'fbg': 7.8}
    assert captured['user_info']['age'] == 71


def test_ml_and_chronic_pages_reject_mock_weather(client, db_session, monkeypatch):
    user = _create_user(db_session, username='tool_mock_weather_user')
    user.age, user.community = 71, '都昌县'
    db_session.commit()
    _login_as(client, user.id)

    monkeypatch.setattr(
        'blueprints.tools.get_weather_with_cache',
        lambda _location: ({'temperature': 37, 'humidity': 70, 'data_source': 'Demo', 'is_mock': True}, False),
    )

    class UnexpectedService:
        def __getattr__(self, _name):
            raise AssertionError('模拟天气不应进入风险服务')

    class UnavailableML(UnexpectedService):
        def get_model_status(self):
            return {'model_loaded': False, 'reference_available': False}

    monkeypatch.setattr('blueprints.tools.get_ml_service', lambda: UnavailableML())
    monkeypatch.setattr('blueprints.tools.get_chronic_service', lambda: UnexpectedService())

    ml_response = client.post(
        '/ml-prediction',
        data={'location': '都昌', 'age': '72', 'csrf_token': 'test-csrf-token'},
        follow_redirects=True,
    )
    chronic_response = client.post(
        '/chronic-risk',
        data={'disease': 'hypertension', 'symptom_level': 'none', 'csrf_token': 'test-csrf-token'},
        follow_redirects=True,
    )

    assert ml_response.status_code == 200
    assert chronic_response.status_code == 200
    assert '健康关注线索暂时无法生成' in ml_response.get_data(as_text=True)
    assert '暂时无法核对实况' in chronic_response.get_data(as_text=True)
    assert '核对余药' in chronic_response.get_data(as_text=True)
    assert '模拟值不会进入' not in ml_response.get_data(as_text=True)
    assert '模拟值不会进入' not in chronic_response.get_data(as_text=True)
    assert '本次天气调整关注分' not in ml_response.get_data(as_text=True)
    assert '综合风险评分' not in chronic_response.get_data(as_text=True)


def test_chronic_risk_get_shows_empty_state_without_synthetic_result(client, db_session):
    user = _create_user(db_session, username='chronic_empty_user')
    _login_as(client, user.id)

    response = client.get('/chronic-risk')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '今天出门或取药，要准备什么' in body
    assert '查看本人清单' in body
    assert 'name="symptom_level"' in body
    assert 'name="symptoms"' not in body
    assert '今天先核对这些事' not in body
    assert '示例评分或示例医疗建议' not in body
    assert '>58<' not in body
    assert '本周内到社区医生处复诊' not in body
    assert '综合当前数据,控制偏向偏松' not in body
    assert '血压波动' not in body


def test_chronic_risk_service_uses_submitted_vitals():
    from services.chronic_risk_service import ChronicRiskService

    service = ChronicRiskService()
    weather = {'temperature': 24, 'humidity': 60, 'aqi': 45}
    base = service.predict_individual_risk(
        {'age': 45, 'gender': '男', 'chronic_diseases': [], 'vitals': {'sbp': 120, 'fbg': 5.2}},
        weather,
        target_diseases=['general'],
    )
    high = service.predict_individual_risk(
        {'age': 45, 'gender': '男', 'chronic_diseases': [], 'vitals': {'sbp': 178, 'fbg': 9.2}},
        weather,
        target_diseases=['general'],
    )

    assert high['overall_risk']['score'] > base['overall_risk']['score']
    assert high['vital_adjustment']['score_adjustment'] > base['vital_adjustment']['score_adjustment']


def test_cooling_page_empty_database_does_not_render_default_resources(client, db_session, monkeypatch):
    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda location: ({'temperature': 27.5, 'is_mock': False, 'data_source': 'QWeather'}, False),
    )

    response = client.get('/cooling?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '都昌还没有登记的避暑地点' in body
    assert '这里只列已登记的地点' in body
    assert '都昌县图书馆' not in body
    assert '万达广场' not in body
    assert '人民公园纳凉亭' not in body


def test_cooling_page_renders_real_resources_only(client, db_session, monkeypatch):
    from core.db_models import CoolingResource

    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda location: ({'temperature': 27.5, 'is_mock': False, 'data_source': 'QWeather'}, False),
    )
    db_session.add(CoolingResource(
        community_code='都昌',
        name='真实图书馆',
        resource_type='图书馆',
        address_hint='真实路 1 号',
        open_hours='09:00-18:00',
        has_ac=True,
        is_accessible=True,
        contact_hint='服务台登记',
        notes='仅展示真实录入信息',
        is_active=True,
    ))
    db_session.commit()

    response = client.get('/cooling?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '真实图书馆' in body
    assert '真实路 1 号' in body
    assert '09:00-18:00' in body
    assert '服务台登记' in body
    assert '仅展示真实录入信息' in body
    assert '距你' not in body
    assert '都昌县图书馆' not in body
    assert '万达广场' not in body


def test_cooling_resource_type_filter_accepts_legacy_type_alias(client, db_session, monkeypatch):
    from core.db_models import CoolingResource

    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda location: ({'temperature': 27.5, 'is_mock': False, 'data_source': 'QWeather'}, False),
    )
    db_session.add_all([
        CoolingResource(
            community_code='都昌',
            name='真实图书馆',
            resource_type='图书馆',
            address_hint='真实路 1 号',
            is_active=True,
        ),
        CoolingResource(
            community_code='都昌',
            name='真实商场',
            resource_type='商场',
            address_hint='商业路 2 号',
            is_active=True,
        ),
    ])
    db_session.commit()

    response = client.get('/cooling?type=图书馆')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '真实图书馆' in body
    assert '真实商场' not in body
    assert 'name="resource_type"' in body
    assert '<option value="图书馆" selected>' in body


def test_cooling_resource_type_takes_precedence_over_legacy_type(client, db_session, monkeypatch):
    from core.db_models import CoolingResource

    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda location: ({'temperature': 27.5, 'is_mock': False, 'data_source': 'QWeather'}, False),
    )
    db_session.add_all([
        CoolingResource(
            community_code='都昌',
            name='真实图书馆',
            resource_type='图书馆',
            address_hint='真实路 1 号',
            is_active=True,
        ),
        CoolingResource(
            community_code='都昌',
            name='真实商场',
            resource_type='商场',
            address_hint='商业路 2 号',
            is_active=True,
        ),
    ])
    db_session.commit()

    response = client.get('/cooling?resource_type=商场&type=图书馆')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '真实商场' in body
    assert '真实图书馆' not in body
    assert '<option value="商场" selected>' in body


def test_cooling_community_filter_supports_new_and_legacy_query_names(client, db_session, monkeypatch):
    from core.db_models import CoolingResource

    monkeypatch.setattr(
        'services.public_service.get_weather_with_cache',
        lambda location: ({'temperature': 27.5, 'is_mock': False, 'data_source': 'QWeather'}, False),
    )
    db_session.add_all([
        CoolingResource(
            community_code='甲村',
            name='甲村纳凉点',
            resource_type='活动中心',
            is_active=True,
        ),
        CoolingResource(
            community_code='乙村',
            name='乙村纳凉点',
            resource_type='活动中心',
            is_active=True,
        ),
    ])
    db_session.commit()

    response = client.get('/cooling?community=甲村')
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert '甲村纳凉点' in body
    assert '乙村纳凉点' not in body
    assert 'name="community"' in body
    assert 'value="甲村"' in body

    legacy_response = client.get('/cooling?location=乙村')
    legacy_body = legacy_response.get_data(as_text=True)
    assert legacy_response.status_code == 200
    assert '乙村纳凉点' in legacy_body
    assert '甲村纳凉点' not in legacy_body
    assert 'name="community"' in legacy_body
    assert 'value="乙村"' in legacy_body


def test_forecast_7day_shows_actions_without_air_or_unverified_clinic_claims(client, db_session, monkeypatch):
    from week_inputs import week, use_week
    user = _create_user(db_session, username='forecast_cold_no_aqi_user')
    _login_as(client, user.id)
    rows, meta = week()
    use_week(monkeypatch, rows, meta)
    response = client.get('/forecast-7day')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    for label in ('七日预报不带未来空气质量', '核对逐时气温和风速', '约好回家时间',
                  '先确认当天值班、取药和交通安排', '确认休息点开放时间', '不用于个人患病判断'):
        assert label in body
    for key in ('doctor', 'resident', 'caregiver', 'community'):
        assert f'data-role="{key}"' in body
    for unsupported in ('全县汇总门诊时间序列回测校准', '校准状态：已核验', 'NB2 精确分布',
                        '补水 1.5L+', '05:00–09:00', '机构负荷复核'):
        assert unsupported not in body


def test_family_member_form_renders_and_persists_optional_closed_medication_codes(
    client,
    db_session,
):
    from core.constants import MEDICATION_CLASS_ORDER
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session, username='family_closed_med_user')
    _login_as(client, user.id)

    get_resp = client.get('/family-members/new')
    assert get_resp.status_code == 200
    get_body = get_resp.get_data(as_text=True)
    assert '切勿自行停药或调整剂量' in get_body
    for code in MEDICATION_CLASS_ORDER:
        assert f'value="{code}"' in get_body
    assert 'name="med_storage_env_code"' in get_body
    assert 'name="med_supply_buffer_code"' in get_body
    assert 'name="med_climate_review_code"' in get_body
    assert 'name="indoor_cooling_code"' in get_body
    assert 'name="indoor_heating_code"' in get_body

    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'member-closed-med-csrf'

    post_resp = client.post(
        '/family-members/new',
        data={
            'csrf_token': 'member-closed-med-csrf',
            'name': '李奶奶',
            'relation': '祖母',
            'age': '79',
            'gender': '女性',
            'medication_class_codes': ['MED_RAAS', 'MED_DIURETIC'],
            'med_storage_env_code': 'ac_room',
            'med_supply_buffer_code': 'ge_14d',
            'med_climate_review_code': 'reviewed_within_90d',
            'indoor_cooling_code': 'ac_available',
            'indoor_heating_code': 'electric_heater',
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 302
    member = FamilyMember.query.filter_by(user_id=user.id, name='李奶奶').one()
    profile = FamilyMemberProfile.query.filter_by(member_id=member.id).one()
    assert 'MED_RAAS' in profile.medication_class_codes
    assert 'MED_DIURETIC' in profile.medication_class_codes
    assert profile.med_storage_env_code == 'ac_room'
    assert profile.med_supply_buffer_code == 'ge_14d'
    assert profile.med_climate_review_code == 'reviewed_within_90d'
    assert profile.indoor_cooling_code == 'ac_available'
    assert profile.indoor_heating_code == 'electric_heater'

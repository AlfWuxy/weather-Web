"""从个人页面提交合成表单，核对日志内容和页面反馈。"""
import logging
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import StatementError

from core.db_models import User
from services.health_risk_service import HealthRiskService
from services.user import assessment_service, profile_service


@pytest.fixture
def account(client, db_session):
    user = User(username='synthetic-private-account-61', password_hash='unused')
    db_session.add(user)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
        session['_csrf_token'] = 'user-log-csrf'
    return user


def _submit(client, path, expected_flash, **fields):
    response = client.post(path, data={'csrf_token': 'user-log-csrf', **fields})
    assert response.status_code == 302
    assert response.location == path
    with client.session_transaction() as session:
        assert session['_flashes'] == [expected_flash]


def _assert_log(caplog, logger, level, message, *private_values):
    for value in private_values:
        assert value not in caplog.text
    records = [record for record in caplog.records if record.name == logger.name]
    assert [(record.levelno, record.getMessage()) for record in records] == [(level, message)]
    assert not (records[0].exc_info or records[0].exc_text or records[0].stack_info)


def test_profile_save_logs_action_only(client, db_session, account, caplog):
    email = 'profile-private-62@example.invalid'
    with caplog.at_level(logging.INFO, logger=profile_service.__name__):
        _submit(client, '/profile', ('success', '个人信息更新成功'), form_id='basic', email=email)
    db_session.refresh(account)
    assert account.email == email
    _assert_log(caplog, profile_service.logger, logging.INFO, '用户更新个人信息', account.username, email)


def test_token_creation_failure_logs_type_only(client, account, monkeypatch, caplog):
    token_name = 'synthetic-token-name-63'
    cause = 'synthetic-private-token-64'
    error = RuntimeError(token_name)
    error.__cause__ = ValueError(cause)
    create = Mock(side_effect=error)
    monkeypatch.setattr(profile_service, 'create_api_token', create)

    _submit(client, '/profile', ('error', '生成失败，请稍后重试。'), form_id='api_token', token_name=token_name)
    create.assert_called_once_with(account.id, name=token_name)
    _assert_log(caplog, profile_service.logger, logging.ERROR, 'API token create failed: RuntimeError',
                account.username, token_name, cause)


def test_assessment_failure_omits_sql_and_fields(client, account, monkeypatch, caplog):
    symptom = 'private-symptom-65'
    condition = 'private-weather-66'
    statement = 'SELECT synthetic_assessment_column'
    cause = 'synthetic-assessment-cause-67'
    weather = {'data_source': 'QWeather', 'temperature': 25, 'weather_condition': condition}
    monkeypatch.setattr(assessment_service, 'get_weather_with_cache', lambda _: (weather, False))

    def fail_assessment(self, user_profile, weather_data, screening):
        params = {'symptom': screening['symptom_level'], 'weather': weather_data['weather_condition']}
        raise StatementError('评估查询失败', statement, params, ValueError(cause))

    monkeypatch.setattr(HealthRiskService, 'assess_personal_weather_health_risk', fail_assessment)
    _submit(client, '/health-assessment', ('error', '评估过程出现异常，请稍后重试。'), symptom_level=symptom)
    _assert_log(caplog, assessment_service.logger, logging.ERROR, '健康风险评估失败: StatementError',
                account.username, symptom, condition, statement, cause)

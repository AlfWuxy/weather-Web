"""用合成字段核对站内通知和家庭健康指标的失败日志。"""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import health_profiles, notifications


@pytest.mark.parametrize(('stage', 'action'), [
    ('quota', '通知配额检查失败，已阻止发送'), ('write', '通知写入失败'),
])
def test_notification_failures_rollback_without_logging_contents(
    app, db_session, monkeypatch, caplog, stage, action,
):
    marker = 'SYNTHETIC_NOTIFICATION_CONTENT'

    def fail(*args):
        raise RuntimeError(marker)

    app.config['FEATURE_NOTIFICATIONS'] = True
    rollback = Mock(wraps=db_session.rollback)
    monkeypatch.setattr(db_session, 'rollback', rollback)
    if stage == 'quota':
        monkeypatch.setattr(notifications, '_notification_daily_count', fail)
    else:
        monkeypatch.setattr(db_session, 'commit', fail)
    assert notifications.create_notification(1, marker, marker) is None

    rollback.assert_called_once_with()
    assert notifications.Notification.query.count() == 0
    assert caplog.messages == [f'{action}: RuntimeError']
    assert caplog.records[0].levelname == 'WARNING'
    assert marker not in caplog.text


def test_invalid_metrics_preserve_score_and_hide_field_values(caplog):
    marker = 'SYNTHETIC_METRIC_VALUE'
    member = SimpleNamespace(age=70, chronic_diseases=None)
    metrics = {'blood_pressure': f'{marker}/90', 'blood_sugar': marker, 'heart_rate': marker}
    profile = SimpleNamespace(metrics=json.dumps(metrics), risk_tags=None, weather_thresholds=None)
    with caplog.at_level('DEBUG', logger=health_profiles.__name__):
        risk = health_profiles.compute_member_risk(member, profile)

    assert risk == {'score': 40, 'level': 'medium', 'label': '中风险', 'reasons': ['老年']}
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ('DEBUG', f'Invalid {metric} format: ValueError')
        for metric in ('blood pressure', 'blood sugar', 'heart rate')
    ]
    assert marker not in caplog.text

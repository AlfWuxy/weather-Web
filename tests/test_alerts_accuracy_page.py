# -*- coding: utf-8 -*-
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from flask import template_rendered

from core.db_models import Community, MedicalRecord, WeatherAlert
from services import alert_accuracy, alert_evaluation


def _seed_alerts_accuracy_data(db_session):
    db_session.add(Community(name='测试社区', population=1300))

    start_day = date(2025, 10, 1)
    spike_indexes = {12, 24, 36, 48}
    for idx in range(60):
        day = start_day + timedelta(days=idx)
        visits = 5 if idx in spike_indexes else 1
        for visit_idx in range(visits):
            db_session.add(MedicalRecord(
                patient_name=f'病例-{idx}-{visit_idx}',
                gender='男' if visit_idx % 2 == 0 else '女',
                age=67 if visit_idx % 2 == 0 else 43,
                visit_time=datetime(day.year, day.month, day.day, 8, 0, tzinfo=timezone.utc),
                disease_category='呼吸系统',
                community='测试社区'
            ))

    alert_specs = [
        (start_day + timedelta(days=11), '高温', '黄色预警', '预计升温，可能影响健康'),
        (start_day + timedelta(days=23), '高温', '橙色预警', '预计持续高温，较可能发生风险'),
        (start_day + timedelta(days=30), '降温', '蓝色预警', '短时降温提醒'),
        (start_day + timedelta(days=47), '高温', '红色预警', '已发生高温过程'),
        (start_day + timedelta(days=52), '降温', '蓝色预警', '预计轻度降温')
    ]
    for alert_day, alert_type, level, desc in alert_specs:
        db_session.add(WeatherAlert(
            alert_date=datetime(alert_day.year, alert_day.month, alert_day.day, 7, 20, tzinfo=timezone.utc),
            location='测试社区',
            alert_type=alert_type,
            alert_level=level,
            description=desc,
            affected_communities='["测试社区"]',
            disease_correlation='{}'
        ))

    db_session.commit()


def test_alerts_accuracy_get_shows_academic_sections(admin_client):
    response = admin_client.get('/alerts/accuracy')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '预警准确率统计' in html
    assert 'name="threshold_q"' in html
    assert 'name="follow_days"' in html
    assert '混淆矩阵（2×2）' in html


def test_alerts_accuracy_post_renders_verification_metrics(admin_client, db_session):
    _seed_alerts_accuracy_data(db_session)

    report = {}

    def capture_report(sender, template, context, **extra):
        report['summary'] = context['data_summary']
        report['weeks'] = context['weekly_calibration_rows']

    with template_rendered.connected_to(capture_report, admin_client.application):
        response = admin_client.post(
            '/alerts/accuracy',
            data={
                'start_date': '2025-10-01',
                'end_date': '2025-11-30',
                'location': '测试社区',
                'follow_days': '3',
                'threshold_q': '0.95',
                'min_days': '5',
                'csrf_token': 'test-csrf-token'
            },
            follow_redirects=True
        )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'CSI（Critical Success Index）' in html
    assert '可靠性图（Reliability Diagram）' in html
    assert '阈值敏感性（分位数）' in html
    assert 'Brier Score' in html
    assert 'ROC AUC' in html
    assert '周度校准跟踪（自动）' in html
    assert 'CAP certainty 校准表' in html

    # 固定的 60 天观测中有 5 条预警，末周有两条，各周样本数不同。
    summary = report['summary']
    assert summary['reliability_n'] == 5
    for key, expected in {
        'brier_score': 0.2165, 'brier_skill': 0.09791666666666667,
        'sharpness': 0.0485, 'roc_auc': 5 / 6, 'pod': 75.0, 'far': 85.0,
    }.items():
        assert summary[key] == pytest.approx(expected), key
    weeks = report['weeks']
    assert [row['sample_count'] for row in weeks] == [1, 1, 1, 2]
    assert [row['brier_score'] for row in weeks] == pytest.approx([0.04, 0.04, 0.36, 0.32125])
    assert [row['sharpness'] for row in weeks] == pytest.approx([0, 0, 0, 0.005625])


def test_sensitivity_reads_each_window_once_and_calibrates_only_the_selected_threshold(admin_client, db_session):
    _seed_alerts_accuracy_data(db_session)
    # 五条预警来自同一社区、四个自然周。阈值按档计算，校准只做全期和四周。
    with (
        patch.object(alert_evaluation, 'percentile', wraps=alert_evaluation.percentile) as threshold,
        patch.object(alert_evaluation, 'alert_cap_semantics', wraps=alert_evaluation.alert_cap_semantics) as cap,
        patch.object(alert_accuracy, 'brier_score_from_pairs', wraps=alert_accuracy.brier_score_from_pairs) as brier,
        patch.object(alert_accuracy, 'roc_auc_from_pairs', wraps=alert_accuracy.roc_auc_from_pairs) as auc,
    ):
        response = admin_client.get('/alerts/accuracy?start_date=2025-10-01&end_date=2025-11-30&threshold_q=0.95')
    assert response.status_code == 200
    assert threshold.call_count == len(alert_evaluation.THRESHOLD_QUANTILES)
    assert cap.call_count == 5
    assert brier.call_count == auc.call_count == 5

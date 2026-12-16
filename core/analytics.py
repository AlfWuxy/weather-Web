# -*- coding: utf-8 -*-
"""Analytics helpers."""
from datetime import timedelta

from core.db_models import HealthRiskAssessment
from services.analysis_statistics import pearson_corr as pearson_corr


def get_high_risk_streak(user_id, max_days=14):
    """计算连续高风险天数"""
    if not user_id:
        return 0
    assessments = HealthRiskAssessment.query.filter_by(
        user_id=user_id
    ).order_by(HealthRiskAssessment.assessment_date.desc()).limit(max_days * 2).all()
    if not assessments:
        return 0
    streak = 0
    latest_date = assessments[0].assessment_date.date()
    expected_date = latest_date
    seen = set()
    for assessment in assessments:
        day = assessment.assessment_date.date()
        if day in seen:
            continue
        seen.add(day)
        if day != expected_date:
            break
        if assessment.risk_level != '高风险':
            break
        streak += 1
        expected_date = expected_date - timedelta(days=1)
    return streak

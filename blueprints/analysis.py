"""分析页面和报表的 URL 注册，endpoint 与公开链接保持一致。"""
from flask import Blueprint

from blueprints.analysis_alerts import alerts_history, alerts_accuracy
from blueprints.analysis_exposure import (
    analysis_history,
    analysis_heatmap,
    analysis_lag,
    analysis_community_compare,
)
from blueprints.analysis_reports import (
    reports_center,
    reports_export,
    annual_report,
    pilot_dashboard,
    pilot_export_csv,
    model_quality,
)

bp = Blueprint('analysis', __name__)

bp.add_url_rule('/analysis/history', view_func=analysis_history, methods=['GET', 'POST'])
bp.add_url_rule('/analysis/heatmap', view_func=analysis_heatmap, methods=['GET', 'POST'])
bp.add_url_rule('/analysis/lag', view_func=analysis_lag, methods=['GET', 'POST'])
bp.add_url_rule('/analysis/community-compare', view_func=analysis_community_compare, methods=['GET', 'POST'])
bp.add_url_rule('/alerts/history', view_func=alerts_history, methods=['GET', 'POST'])
bp.add_url_rule('/alerts/accuracy', view_func=alerts_accuracy, methods=['GET', 'POST'])
bp.add_url_rule('/reports', view_func=reports_center)
bp.add_url_rule('/reports/export', view_func=reports_export, methods=['POST'])
bp.add_url_rule('/annual-report', view_func=annual_report)
bp.add_url_rule('/analysis/pilot', view_func=pilot_dashboard)
bp.add_url_rule('/analysis/pilot/export.csv', view_func=pilot_export_csv)
bp.add_url_rule('/analysis/model-quality', view_func=model_quality)

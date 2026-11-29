"""个人年度报告、管理报表与试点结果导出。"""
import csv
import io
import json
import logging
from datetime import timedelta

from flask import flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from core.audit import log_audit
from core.auth import admin_page_required
from core.db_models import (
    AlertDelivery,
    HealthDiary,
    HealthRiskAssessment,
    MedicalRecord,
    Pair,
    UsageEvent,
    WeatherAlert,
    WeatherData,
)
from core.extensions import db
from core.guest import is_guest_user
from core.time_utils import date_to_utc_end, date_to_utc_start, today_local, utcnow
from utils.csv_export import spreadsheet_cell

logger = logging.getLogger('blueprints.analysis')


@admin_page_required
def reports_center():
    """报告导出"""
    return render_template('reports.html')


@admin_page_required
def reports_export():
    """导出周报/月报"""
    report_type = request.form.get('report_type', 'weekly')
    report_format = request.form.get('format', 'excel')

    log_audit(
        'reports_export',
        resource_type='reports',
        metadata={'type': report_type, 'format': report_format}
    )

    end_date = today_local()
    if report_type == 'monthly':
        start_date = end_date - timedelta(days=30)
        title = '月报'
    else:
        start_date = end_date - timedelta(days=7)
        title = '周报'

    summary = {
        'period': f"{start_date} ~ {end_date}",
        'total_visits': MedicalRecord.query.filter(
            MedicalRecord.visit_time.isnot(None),
            MedicalRecord.visit_time >= date_to_utc_start(start_date),
            MedicalRecord.visit_time <= date_to_utc_end(end_date)
        ).count(),
        'total_alerts': WeatherAlert.query.filter(
            WeatherAlert.alert_date >= date_to_utc_start(start_date),
            WeatherAlert.alert_date <= date_to_utc_end(end_date)
        ).count(),
        'total_assessments': HealthRiskAssessment.query.filter(
            HealthRiskAssessment.assessment_date >= date_to_utc_start(start_date),
            HealthRiskAssessment.assessment_date <= date_to_utc_end(end_date)
        ).count()
    }

    disease_stats = db.session.query(
        MedicalRecord.disease_category,
        db.func.count(MedicalRecord.id)
    ).filter(
        MedicalRecord.disease_category.isnot(None),
        MedicalRecord.visit_time.isnot(None),
        MedicalRecord.visit_time >= date_to_utc_start(start_date),
        MedicalRecord.visit_time <= date_to_utc_end(end_date)
    ).group_by(MedicalRecord.disease_category).order_by(
        db.func.count(MedicalRecord.id).desc()
    ).limit(10).all()

    weather_stats = db.session.query(
        db.func.avg(WeatherData.temperature),
        db.func.avg(WeatherData.humidity),
        db.func.avg(WeatherData.aqi)
    ).filter(
        WeatherData.date >= start_date,
        WeatherData.date <= end_date
    ).first()

    avg_temp = round(weather_stats[0], 2) if weather_stats and weather_stats[0] is not None else None
    avg_humidity = round(weather_stats[1], 2) if weather_stats and weather_stats[1] is not None else None
    avg_aqi = round(weather_stats[2], 2) if weather_stats and weather_stats[2] is not None else None

    if report_format == 'excel':
        import pandas as pd
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            pd.DataFrame([summary]).to_excel(writer, index=False, sheet_name='summary')
            pd.DataFrame(disease_stats, columns=['disease_category', 'count']).to_excel(
                writer, index=False, sheet_name='top_diseases'
            )
            # 分类来自导入资料，按原文写入，避免 Excel 将名称解释为公式或错误值。
            sheet = writer.sheets['top_diseases']
            for row in sheet.iter_rows(min_row=2, max_col=1):
                row[0].data_type = 's'
            pd.DataFrame([{
                'avg_temperature': avg_temp,
                'avg_humidity': avg_humidity,
                'avg_aqi': avg_aqi
            }]).to_excel(writer, index=False, sheet_name='weather')
        output.seek(0)
        filename = f"{title}_{end_date}.xlsx"
        return send_file(
            output,
            as_attachment=True,
            download_name=filename,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

    if report_format == 'pdf':
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=A4)
        try:
            pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
            pdf.setFont('STSong-Light', 12)
        except Exception as exc:
            logger.warning("PDF font registration failed: %s", exc)
        pdf.setTitle(f"{title}")
        pdf.drawString(50, 800, f"{title} - {summary['period']}")
        pdf.drawString(50, 780, f"总门诊量: {summary['total_visits']}")
        pdf.drawString(50, 760, f"预警次数: {summary['total_alerts']}")
        pdf.drawString(50, 740, f"评估次数: {summary['total_assessments']}")
        pdf.drawString(50, 720, f"平均温度: {avg_temp if avg_temp is not None else '--'}°C")
        pdf.drawString(50, 700, f"平均湿度: {avg_humidity if avg_humidity is not None else '--'}%")
        pdf.drawString(50, 680, f"平均AQI: {avg_aqi if avg_aqi is not None else '--'}")
        pdf.drawString(50, 650, "Top疾病:")
        y = 630
        for disease, count in disease_stats:
            pdf.drawString(70, y, f"{disease}: {count}")
            y -= 18
            if y < 80:
                pdf.showPage()
                y = 800
        pdf.save()
        buffer.seek(0)
        filename = f"{title}_{end_date}.pdf"
        return send_file(buffer, as_attachment=True, download_name=filename, mimetype='application/pdf')

    flash('不支持的导出格式', 'error')
    return redirect(url_for('analysis.reports_center'))


@login_required
def annual_report():
    """年度健康报告"""
    if is_guest_user(current_user):
        flash('游客模式无法生成年度报告，请注册/登录正式账号', 'error')
        return redirect(url_for('user.user_dashboard'))

    end_date = today_local()
    start_date = end_date - timedelta(days=365)

    # 使用 UTC-aware 时间比较（assessment_date 是 UTC 时间戳）
    assessments = HealthRiskAssessment.query.filter(
        HealthRiskAssessment.user_id == current_user.id,
        HealthRiskAssessment.assessment_date >= date_to_utc_start(start_date),
        HealthRiskAssessment.assessment_date <= date_to_utc_end(end_date)
    ).all()

    diary_entries = HealthDiary.query.filter(
        HealthDiary.user_id == current_user.id,
        HealthDiary.entry_date >= start_date,
        HealthDiary.entry_date <= end_date
    ).all()

    risk_scores = [a.risk_score for a in assessments if a.risk_score is not None]
    avg_risk = round(sum(risk_scores) / len(risk_scores), 2) if risk_scores else None
    level_counts = {'低风险': 0, '中风险': 0, '高风险': 0}
    for a in assessments:
        level_counts[a.risk_level] = level_counts.get(a.risk_level, 0) + 1

    severity_counts = {}
    for entry in diary_entries:
        severity = entry.severity or '未填写'
        severity_counts[severity] = severity_counts.get(severity, 0) + 1

    return render_template(
        'annual_report.html',
        start_date=start_date.strftime('%Y-%m-%d'),
        end_date=end_date.strftime('%Y-%m-%d'),
        total_assessments=len(assessments),
        avg_risk=avg_risk,
        level_counts=level_counts,
        diary_count=len(diary_entries),
        severity_counts=severity_counts
    )


@admin_page_required
def pilot_dashboard():
    """试点数据看板（管理员）"""
    days = request.args.get('days', default=30, type=int)
    days = max(1, min(days, 365))

    now = utcnow()
    start_ts = now - timedelta(days=days)
    start_7d = now - timedelta(days=7)
    start_30d = now - timedelta(days=30)

    pairs_total = Pair.query.filter_by(status='active').count()
    elders_total = Pair.query.filter(Pair.status == 'active', Pair.member_id.isnot(None)).count()

    # 活跃 caregiver：近N天有 usage_events
    active_7d = db.session.query(db.func.count(db.func.distinct(UsageEvent.user_id))).filter(
        UsageEvent.user_id.isnot(None),
        UsageEvent.created_at >= start_7d
    ).scalar() or 0
    active_30d = db.session.query(db.func.count(db.func.distinct(UsageEvent.user_id))).filter(
        UsageEvent.user_id.isnot(None),
        UsageEvent.created_at >= start_30d
    ).scalar() or 0

    # 推送投递与CTR
    sent = AlertDelivery.query.filter(AlertDelivery.sent_at >= start_ts, AlertDelivery.status == 'sent').count()
    failed = AlertDelivery.query.filter(AlertDelivery.sent_at >= start_ts, AlertDelivery.status == 'failed').count()
    clicked = AlertDelivery.query.filter(AlertDelivery.sent_at >= start_ts, AlertDelivery.clicked_at.isnot(None)).count()
    ctr = round(clicked / sent, 4) if sent else 0.0

    template_copy = UsageEvent.query.filter(
        UsageEvent.created_at >= start_ts,
        UsageEvent.event_type == 'template_copy'
    ).count()
    template_pairs = db.session.query(db.func.count(db.func.distinct(UsageEvent.pair_id))).filter(
        UsageEvent.created_at >= start_ts,
        UsageEvent.event_type == 'template_copy',
        UsageEvent.pair_id.isnot(None)
    ).scalar() or 0

    feedback_count = UsageEvent.query.filter(
        UsageEvent.created_at >= start_ts,
        UsageEvent.event_type == 'feedback_submitted'
    ).count()

    wxoa_land = UsageEvent.query.filter(
        UsageEvent.created_at >= start_ts,
        UsageEvent.event_type == 'wxoa_land'
    ).count()

    location_expr = db.func.coalesce(Pair.location_query, Pair.community_code).label('location')
    cnt_expr = db.func.count(Pair.id).label('cnt')
    location_rows = db.session.query(
        location_expr,
        cnt_expr
    ).filter(
        Pair.status == 'active'
    ).group_by(location_expr).order_by(cnt_expr.desc()).limit(20).all()
    location_coverage = [{'location': r[0] or '', 'count': int(r[1] or 0)} for r in location_rows]

    return render_template(
        'analysis_pilot.html',
        days=days,
        pairs_total=pairs_total,
        elders_total=elders_total,
        active_7d=active_7d,
        active_30d=active_30d,
        push_sent=sent,
        push_failed=failed,
        push_clicked=clicked,
        push_ctr=ctr,
        template_copy=template_copy,
        template_pairs=template_pairs,
        feedback_count=feedback_count,
        wxoa_land=wxoa_land,
        location_coverage=location_coverage,
    )


@admin_page_required
def pilot_export_csv():
    """导出试点埋点（CSV）"""
    days = request.args.get('days', default=30, type=int)
    days = max(1, min(days, 365))
    start_ts = utcnow() - timedelta(days=days)

    events = UsageEvent.query.filter(
        UsageEvent.created_at >= start_ts
    ).order_by(UsageEvent.created_at.desc()).all()

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(['created_at', 'event_type', 'user_id', 'pair_id', 'member_id', 'source', 'meta_json'])
    for e in events:
        writer.writerow([spreadsheet_cell(value) for value in [
            e.created_at.isoformat() if e.created_at else '',
            e.event_type or '',
            e.user_id or '',
            e.pair_id or '',
            e.member_id or '',
            e.source or '',
            e.meta_json or '',
        ]])

    data = out.getvalue().encode('utf-8-sig')  # Excel-friendly
    return send_file(
        io.BytesIO(data),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'pilot_events_last_{days}d.csv',
    )


@admin_page_required
def model_quality():
    """模型可靠性（护栏 + 回测报告）"""
    from pathlib import Path

    base_dir = Path(__file__).resolve().parents[1]
    report_path = base_dir / 'tmp' / 'backtest_report.json'

    report = None
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding='utf-8'))
        except Exception:
            report = None

    return render_template('analysis_model_quality.html', report=report, report_path=str(report_path))

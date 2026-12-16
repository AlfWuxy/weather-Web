"""从管理报表下载入口检查三张工作表及字段类型。"""
from io import BytesIO

from openpyxl import load_workbook


def test_report_exports_category_as_text_and_keeps_numeric_cells(admin_client, db_session):
    from core.db_models import MedicalRecord, WeatherData
    from core.time_utils import today_local, utcnow

    label = '=合成分类'
    db_session.add(MedicalRecord(visit_time=utcnow(), disease_category=label))
    db_session.add(WeatherData(date=today_local(), location='合成站点', temperature=20.5, humidity=60, aqi=25))
    db_session.commit()
    with admin_client.session_transaction() as session:
        csrf = session['_csrf_token']
    response = admin_client.post('/reports/export', data={'format': 'excel', 'csrf_token': csrf})
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.data))
    try:
        assert workbook.sheetnames == ['summary', 'top_diseases', 'weather']
        assert list(workbook['summary'].values)[1][1:] == (1, 0, 0)
        category, count = workbook['top_diseases'][2]
        assert (category.value, category.data_type) == (label, 's')
        assert (count.value, count.data_type) == (1, 'n')
        assert list(workbook['weather'].values)[1] == (20.5, 60, 25)
    finally:
        workbook.close()

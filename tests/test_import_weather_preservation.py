"""病历导入应保留已有天气观测，缺失的观测继续留空。"""

from datetime import date, datetime
import runpy

import pandas as pd
import pytest

from core.db_models import Community, MedicalRecord, WeatherData
from core.time_utils import today_local


@pytest.mark.parametrize('has_history', [False, True], ids=['empty', 'existing'])
def test_medical_import_preserves_weather(app, db_session, monkeypatch, has_history):
    if has_history:
        db_session.add_all([
            WeatherData(date=today_local(), location='牛家垄周村', temperature=31.25, humidity=0),
            WeatherData(date=date(2001, 2, 3), location='合成站点', temperature_min=-2.5),
        ])
        db_session.commit()
    observations = WeatherData.__table__.select().order_by(WeatherData.id)
    before = db_session.execute(observations).all()
    db_session.remove()

    # 只替换工作簿读取与应用工厂，让真实入口在临时库中完成病历和社区导入。
    synthetic_row = [None] * 15
    synthetic_row[2] = '周合成样本'
    synthetic_row[5] = datetime(2025, 7, 11, 8)
    monkeypatch.setattr(pd, 'read_excel', lambda *args, **kwargs: pd.DataFrame([synthetic_row]))
    monkeypatch.setattr('core.app.create_app', lambda *, register_blueprints: app)

    runpy.run_module('services.pipelines.import_data', run_name='__main__')

    record = MedicalRecord.query.one()
    assert record.patient_name == synthetic_row[2]
    assert Community.query.one().name == record.community
    assert db_session.execute(observations).all() == before

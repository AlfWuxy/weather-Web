"""从四个管理页面验证暴露分析病例读取的字段、批次与分层结果。"""
from datetime import datetime, timedelta

import pytest
from flask import template_rendered
from sqlalchemy import event

from core.db_models import Community, MedicalRecord


@pytest.fixture
def visit_window(db_session):
    first = datetime(2025, 1, 31, 16)  # 上海时间 2 月 1 日零点。
    last = first + timedelta(days=2) - timedelta(microseconds=1)
    rows = [
        (first, '合成甲', '目标', 65, ' WOMAN '),
        (first, '合成甲', '目标', 64, '男士'),
        (last, '合成甲', '目标', None, '男女'),
        (last, '合成甲', '目标', 75, ' F '),
        (last, '合成甲', '目标', None, ' M '),
        (last, '   ', '目标', 80, '女'),
        (last, ' 未登记村 ', '目标', 20, '男'),
        (first, '合成甲', '其他', 90, '女'),
        (first - timedelta(microseconds=1), '合成甲', '目标', 90, '男'),
        (last + timedelta(microseconds=1), '合成甲', '目标', 90, '男'),
        (None, '合成甲', '目标', 90, '男'),
    ]
    db_session.add(Community(name='合成甲', population=75))
    db_session.add_all([
        MedicalRecord(visit_time=visit, community=community, disease_category=disease, age=age, gender=gender)
        for visit, community, disease, age, gender in rows
    ])
    # 跨越读取批次，同日多次就诊都应保留，未知年龄、性别只计入全人群。
    db_session.execute(MedicalRecord.__table__.insert(), [
        {'visit_time': first, 'community': '合成甲', 'disease_category': '目标'} for _ in range(1001)
    ])
    db_session.commit()


@pytest.mark.parametrize(('page', 'stratum', 'extra_fields', 'total'), [
    ('history', 'female', set(), 1006),
    ('heatmap', 'all', set(), 1006),
    ('heatmap', 'elderly', {'age'}, 2),
    ('heatmap', 'non_elderly', {'age'}, 1),
    ('lag', 'female', {'gender'}, 2),
    ('lag', 'male', {'gender'}, 2),
    ('community-compare', 'all', {'community'}, 1008),
    ('community-compare', 'female', {'community', 'gender'}, 3),
])
def test_page_streams_only_the_visit_columns_it_uses(admin_client, db_session, visit_window, page, stratum,
                                                    extra_fields, total):
    report = {}
    visit_reads = []

    def capture_report(sender, template, context, **extra):
        report.update(context)

    def capture_query(connection, cursor, statement, parameters, context, executemany):
        if 'from medical_records' not in ' '.join(statement.lower().split()):
            return
        # 独立的疾病选项查询不读就诊时刻。筛选用的 WHERE 字段并非返回列。
        fields = {column.name for column in context.compiled.statement.selected_columns}
        if 'visit_time' in fields:
            visit_reads.append((fields, context.execution_options.get('yield_per')))

    engine = db_session.get_bind()
    event.listen(engine, 'before_cursor_execute', capture_query)
    try:
        with template_rendered.connected_to(capture_report, admin_client.application):
            response = admin_client.get(f'/analysis/{page}', query_string={
                'start_date': '2025-02-01', 'end_date': '2025-02-02',
                'community': '合成甲', 'disease': '目标', 'stratum': stratum,
            })
    finally:
        event.remove(engine, 'before_cursor_execute', capture_query)

    assert response.status_code == 200
    assert report['data_summary']['total_days'] == 2
    assert report['data_summary']['total_visits'] == total
    if page == 'history':
        assert report['visits'] == [1003, 3]
    elif page == 'community-compare':
        groups = {row['name']: (row['observed'], row['visit_days']) for row in report['stats']}
        expected = {'合成甲': (1006, 2), '未标注社区': (1, 1), '未登记村': (1, 1)}
        if stratum == 'female':
            expected = {'合成甲': (2, 2), '未标注社区': (1, 1)}
        assert groups == expected
    else:
        assert report['data_summary']['filtered_record_count'] == total

    assert [fields for fields, batch_size in visit_reads] == [{'visit_time'} | extra_fields]
    batch_size = visit_reads[0][1]
    assert batch_size is not None and 0 < batch_size < 1001

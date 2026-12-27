"""增加家庭准备信息的分类字段和预报版本表

Revision ID: 0017_holistic_prep_and_vintage
Revises: 0016_cooling_verification
Create Date: 2026-12-12 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = '0017_holistic_prep_and_vintage'
down_revision = '0016_cooling_verification'
branch_labels = None
depends_on = None


NEW_PROFILE_COLUMNS = (
    ('medication_class_codes', sa.Column('medication_class_codes', sa.Text(), nullable=True)),
    ('med_storage_env_code', sa.Column('med_storage_env_code', sa.String(length=32), nullable=True)),
    ('med_supply_buffer_code', sa.Column('med_supply_buffer_code', sa.String(length=16), nullable=True)),
    ('med_climate_review_code', sa.Column('med_climate_review_code', sa.String(length=32), nullable=True)),
    ('indoor_cooling_code', sa.Column('indoor_cooling_code', sa.String(length=24), nullable=True)),
    ('indoor_heating_code', sa.Column('indoor_heating_code', sa.String(length=24), nullable=True)),
)


def _table_exists(inspector, table_name):
    return table_name in inspector.get_table_names()


def _column_names(inspector, table_name):
    if table_name not in inspector.get_table_names():
        return set()
    return {column.get('name') for column in inspector.get_columns(table_name)}


def _index_exists(inspector, table_name, index_name):
    try:
        indexes = inspector.get_indexes(table_name)
    except Exception:
        return False
    return any(idx.get('name') == index_name for idx in indexes)


def _add_columns(table_name, columns, existing):
    missing = [(name, column) for name, column in columns if name not in existing]
    if not missing:
        return
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite':
        with op.batch_alter_table(table_name) as batch_op:
            for _name, column in missing:
                batch_op.add_column(column)
        return
    for _name, column in missing:
        op.add_column(table_name, column)


def _drop_columns(table_name, names, existing):
    removable = [name for name in names if name in existing]
    if not removable:
        return
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite':
        with op.batch_alter_table(table_name) as batch_op:
            for name in removable:
                batch_op.drop_column(name)
        return
    for name in removable:
        op.drop_column(table_name, name)


def upgrade():
    bind = op.get_bind()
    inspector = inspect(bind)

    if _table_exists(inspector, 'family_member_profiles'):
        _add_columns(
            'family_member_profiles',
            NEW_PROFILE_COLUMNS,
            _column_names(inspector, 'family_member_profiles'),
        )

    inspector = inspect(bind)
    if not _table_exists(inspector, 'forecast_vintages'):
        op.create_table(
            'forecast_vintages',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column(
                'location',
                sa.String(length=100),
                nullable=False,
                server_default='都昌县',
            ),
            sa.Column('issue_date', sa.Date(), nullable=False),
            sa.Column('target_date', sa.Date(), nullable=False),
            sa.Column('lead_day', sa.Integer(), nullable=False),
            sa.Column('source', sa.String(length=32), nullable=False),
            sa.Column('vintage_sha256', sa.String(length=64), nullable=False),
            sa.Column('payload_json', sa.Text(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=True),
            sa.UniqueConstraint(
                'location',
                'issue_date',
                'target_date',
                'source',
                'vintage_sha256',
                name='uq_forecast_vintages_identity',
            ),
        )
        op.create_index('ix_forecast_vintages_issue_date', 'forecast_vintages', ['issue_date'])
        op.create_index('ix_forecast_vintages_target_date', 'forecast_vintages', ['target_date'])
        op.create_index('ix_forecast_vintages_source', 'forecast_vintages', ['source'])
        op.create_index('ix_forecast_vintages_sha256', 'forecast_vintages', ['vintage_sha256'])
        return

    inspector = inspect(bind)
    for index_name, columns in (
        ('ix_forecast_vintages_issue_date', ['issue_date']),
        ('ix_forecast_vintages_target_date', ['target_date']),
        ('ix_forecast_vintages_source', ['source']),
        ('ix_forecast_vintages_sha256', ['vintage_sha256']),
    ):
        if not _index_exists(inspector, 'forecast_vintages', index_name):
            op.create_index(index_name, 'forecast_vintages', columns)


def downgrade():
    bind = op.get_bind()
    inspector = inspect(bind)

    if _table_exists(inspector, 'forecast_vintages'):
        op.drop_table('forecast_vintages')

    inspector = inspect(bind)
    if _table_exists(inspector, 'family_member_profiles'):
        _drop_columns(
            'family_member_profiles',
            tuple(name for name, _column in NEW_PROFILE_COLUMNS),
            _column_names(inspector, 'family_member_profiles'),
        )

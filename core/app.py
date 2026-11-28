# -*- coding: utf-8 -*-
"""
天气变化与社区居民健康风险预测系统
主应用入口（蓝图注册）
"""
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from dotenv import load_dotenv
import click
from flask import Flask, current_app
from sqlalchemy import inspect

from core.auth import register_user_loader
from core.config import configure_app
from core.constants import CHRONIC_OPTIONS, DEFAULT_CITY_LABEL, GUEST_ID_PREFIX, RISK_TAG_OPTIONS
from core.extensions import db, init_extensions, login_manager
from core.hooks import register_hooks
from core.input_limits import SafeJSONProvider
from core.resource_budget import ResourceBudget, ResourceLease
from core.db_models import (
    AlertDelivery,
    AuditLog,
    ApiToken,
    Community,
    CommunityDaily,
    CoolingResource,
    DailyStatus,
    Debrief,
    FamilyMember,
    FamilyMemberProfile,
    ForecastCache,
    HealthDiary,
    HealthRiskAssessment,
    MedicalRecord,
    MedicationReminder,
    LocationCache,
    Notification,
    Pair,
    PairLink,
    User,
    UsageEvent,
    WeatherAlert,
    WeatherCache,
    WeatherData
)
from utils.parsers import parse_int
from services import init_services

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# 加载环境变量（.env）
load_dotenv()

# 创建Flask应用
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def create_app(register_blueprints=True):
    """Application factory."""
    app = Flask(
        __name__,
        template_folder=str(PROJECT_ROOT / 'templates'),
        static_folder=str(PROJECT_ROOT / 'static')
    )
    app.json = SafeJSONProvider(app)
    configure_app(app, logger)
    init_extensions(app)
    register_user_loader(login_manager)
    register_hooks(app)
    if register_blueprints:
        _register_blueprints(app)
    register_cli(app)
    init_services(app)
    return app


def register_blueprints(app):
    """Register all application blueprints."""
    from blueprints.public import bp as public_bp
    from blueprints.user import bp as user_bp
    from blueprints.analysis import bp as analysis_bp
    from blueprints.health import bp as health_bp
    from blueprints.admin import bp as admin_bp
    from blueprints.tools import bp as tools_bp
    from blueprints.api import bp as api_bp
    from blueprints.mp_api import bp as mp_api_bp
    from blueprints.guest_experience import bp as guest_experience_bp

    app.register_blueprint(public_bp)
    app.register_blueprint(user_bp)
    app.register_blueprint(analysis_bp)
    app.register_blueprint(health_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(tools_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(mp_api_bp)
    app.register_blueprint(guest_experience_bp)


_register_blueprints = register_blueprints


def register_cli(app):
    """Register CLI commands."""
    @app.cli.command('init-db')
    def init_db_command():
        """Initialize the database schema and default data."""
        run_migrations(app)
        init_db(app)
        click.echo('Database initialized.')


# ======================== 初始化 ========================


def ensure_sqlite_ddl_transaction(connection):
    """sqlite3 传统模式不会为建表发出 BEGIN，需要补上调用方已开启的事务。"""
    if (connection.dialect.name == 'sqlite'
            and not connection.connection.driver_connection.in_transaction):
        connection.exec_driver_sql('BEGIN')


@contextmanager
def migration_context(app):
    """让结构、数据和版本更新共用 Flask 已绑定的数据库事务。"""
    from alembic.config import Config

    config = Config(str(PROJECT_ROOT / 'alembic.ini'))
    config.set_main_option('script_location', str(PROJECT_ROOT / 'migrations').replace('%', '%%'))
    with app.app_context(), db.engine.begin() as connection:
        ensure_sqlite_ddl_transaction(connection)
        config.attributes['connection'] = connection
        yield connection, config


def upgrade_existing_database(connection, config, *, ensure_tables=False):
    """旧数据库升级到 head。无版本行时先补齐表，再让 0002 修复历史列和数据。"""
    from alembic import command
    from alembic.runtime.migration import MigrationContext

    unversioned = not MigrationContext.configure(connection).get_current_heads()
    if ensure_tables or unversioned:
        db.metadata.create_all(bind=connection)
    if unversioned:
        # 0001 的表已由现行模型建立；0002 能识别旧列并保留其中的审计数据。
        command.stamp(config, '0001_feature_extensions')
    command.upgrade(config, 'head')
    if unversioned:
        inspector = inspect(connection)
        for table in db.metadata.sorted_tables:
            actual = {column['name'] for column in inspector.get_columns(table.name)}
            missing = set(table.columns.keys()) - actual
            if missing:
                raise RuntimeError(f"旧库 {table.name} 缺少必要列：{', '.join(sorted(missing))}")
    return unversioned


def run_migrations(app):
    """Run Alembic migrations."""
    try:
        from alembic import command
    except ImportError as exc:
        logger.error("Alembic is not installed; cannot run migrations: %s", exc)
        raise

    # 历史首个迁移依赖早期业务表，无法直接作用于完全空白的数据库。
    # 空库使用当前模型创建完整结构后标记到最新版本；已有数据库仍走标准升级链。
    with migration_context(app) as (connection, alembic_config):
        table_names = set(inspect(connection).get_table_names())
        is_empty_database = not (table_names - {'alembic_version'})
        if is_empty_database:
            db.metadata.create_all(bind=connection)
            command.stamp(alembic_config, 'head', purge=True)
        else:
            upgrade_existing_database(connection, alembic_config)


def init_db(app=None):
    """初始化数据库"""
    # 数据库结构变更请通过 Alembic 迁移：alembic upgrade head
    target_app = app if app is not None else current_app._get_current_object()
    with target_app.app_context():
        # 创建默认管理员（仅在配置了环境变量时）
        admin_username = target_app.config.get('DEFAULT_ADMIN_USERNAME') or os.getenv('DEFAULT_ADMIN_USERNAME')
        admin_password = target_app.config.get('DEFAULT_ADMIN_PASSWORD') or os.getenv('DEFAULT_ADMIN_PASSWORD')
        admin_email = target_app.config.get('DEFAULT_ADMIN_EMAIL') or os.getenv(
            'DEFAULT_ADMIN_EMAIL',
            'admin@example.com'
        )

        if admin_username and admin_password:
            admin = User.query.filter_by(username=admin_username).first()
            if not admin:
                admin = User(
                    username=admin_username,
                    email=admin_email,
                    role='admin'
                )
                admin.set_password(admin_password)
                db.session.add(admin)
                db.session.commit()
            logger.info("默认管理员创建成功：%s", admin_username)
        else:
            logger.warning("未设置默认管理员账号/密码，已跳过创建。")
    target_app.extensions['database_bootstrapped'] = True


def ensure_db_ready(app=None):
    """Ensure database schema is ready for runtime queries."""
    target_app = app if app is not None else current_app._get_current_object()
    if target_app.extensions.get('database_bootstrapped'):
        return
    with target_app.app_context():
        table_names = set(inspect(db.engine).get_table_names())
        if 'users' not in table_names:
            logger.warning("数据库尚未初始化，请运行 flask init-db 或 alembic upgrade head。")
            return
    init_db(target_app)


def main():
    """Run the Flask development server."""
    app = create_app()
    ensure_db_ready(app)
    host = os.getenv('FLASK_HOST', '0.0.0.0')
    port = parse_int(os.getenv('FLASK_PORT'), default=5000)
    app.run(debug=app.config.get('DEBUG', False), host=host, port=port)


if __name__ == '__main__':
    main()

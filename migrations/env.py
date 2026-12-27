import os
import sys
from contextlib import ExitStack
from logging.config import fileConfig

from alembic import context
from flask import has_app_context
from sqlalchemy.engine import Connection

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from core.app import create_app, ensure_sqlite_ddl_transaction  # noqa: E402
from core.extensions import db  # noqa: E402

config = context.config


def migrate(**options):
    context.configure(target_metadata=db.metadata, compare_type=True, **options)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations(bind):
    if context.is_offline_mode():
        migrate(url=bind.engine.url, literal_binds=True)
        return
    # 只关闭本次取得的连接，只提交或回滚本次开启的事务。
    with ExitStack() as resources:
        connection = bind if isinstance(bind, Connection) else resources.enter_context(bind.connect())
        if not connection.in_transaction():
            resources.enter_context(connection.begin())
        ensure_sqlite_ddl_transaction(connection)
        migrate(connection=connection)


bind = config.attributes.get('connection') or config.attributes.get('engine')
if bind is not None:
    run_migrations(bind)
elif has_app_context():
    run_migrations(db.engine)
else:
    # 嵌入调用也可传 -x 选项，只有 Alembic 自己的进程入口才配置控制台。
    main_spec = getattr(sys.modules['__main__'], '__spec__', None)
    is_cli = (getattr(main_spec, 'name', None) == 'alembic.__main__'
              or os.path.basename(sys.argv[0]) in {'alembic', 'alembic.exe', 'alembic-script.py'})
    if config.config_file_name and is_cli:
        fileConfig(config.config_file_name, disable_existing_loggers=False)
    # 临时应用先退出上下文并释放会话，再关闭它自己的连接池。
    with ExitStack() as cleanup, create_app(register_blueprints=False).app_context():
        engine = db.engine
        cleanup.callback(engine.dispose)
        run_migrations(engine)

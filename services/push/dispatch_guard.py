"""同一时刻只允许一轮天气推送。互斥期间不持有数据库写事务。"""

from contextlib import contextmanager, ExitStack
import logging
import os
from pathlib import Path
from threading import Lock

from flask import current_app
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from core.extensions import db


logger = logging.getLogger(__name__)
_LOCAL = Lock()
_SLOT_ID = 0x57454154484552


def _sqlite_slot(stack, database):
    if database in (None, "", ":memory:"):
        # 独立的内存数据库没有另一个进程的句柄，只需防止本进程重入。
        return True
    import fcntl

    directory = Path(current_app.instance_path)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / "weather-dispatch.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _postgres_slot(stack):
    # 会话锁随连接退出自动回收。显式释放失败时不让该会话回到连接池。
    conn = stack.enter_context(db.engine.connect()).execution_options(isolation_level="AUTOCOMMIT")
    if not conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": _SLOT_ID}):
        return False

    def unlock():
        try:
            if not conn.scalar(text("SELECT pg_advisory_unlock(:key)"), {"key": _SLOT_ID}):
                conn.invalidate()
        except SQLAlchemyError:
            conn.invalidate()
            logger.warning("推送互斥锁释放失败，已丢弃对应会话")

    stack.callback(unlock)
    return True


@contextmanager
def dispatch_slot():
    """返回无法执行的闭合原因。无法确认独占时不发送。"""
    with ExitStack() as stack:
        if not _LOCAL.acquire(blocking=False):
            yield "dispatcher_busy"
            return
        stack.callback(_LOCAL.release)
        engine = db.engine
        try:
            if engine.dialect.name == "sqlite":
                acquired = _sqlite_slot(stack, engine.url.database)
            elif engine.dialect.name == "postgresql":
                acquired = _postgres_slot(stack)
            else:
                raise RuntimeError("unsupported database")
        except (AttributeError, ImportError, OSError, SQLAlchemyError, RuntimeError):
            logger.warning("推送互斥机制不可用，已停止本轮发送")
            yield "dispatcher_lock_unavailable"
            return
        yield None if acquired else "dispatcher_busy"

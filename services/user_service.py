"""保留历史导入路径，公开名称由 services.user 定义。"""
from services.user import *  # noqa: F401,F403
from services.user import __all__ as __all__

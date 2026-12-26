"""应用和维护脚本共用的数据库位置规则，不依赖 Flask 或已安装的项目包。"""
import os
from pathlib import Path
from urllib.parse import parse_qs

_ROOT = Path(__file__).resolve().parents[1]
_SQLITE_SCHEMES = ('sqlite:///', 'sqlite+pysqlite:///')
_DEFAULT_NAME = 'health_weather.db'


def _sqlite_parts(uri):
    if isinstance(uri, str):
        uri = uri.strip()
        for scheme in _SQLITE_SCHEMES:
            if uri.startswith(scheme):
                name, sep, query = uri[len(scheme):].partition('?')
                if name and name != ':memory:':
                    return scheme, name, sep + query
    return None


def _has_directory(name):
    return '/' in name or '\\' in name


def resolve_database_uri(repo_root=None):
    """进程配置优先。无配置时先找旧版 storage 库，再找 instance 库。"""
    root = Path(repo_root).resolve() if repo_root is not None else _ROOT
    uri = (os.getenv('DATABASE_URI') or '').strip()
    if uri:
        parts = _sqlite_parts(uri)
        if parts:
            scheme, name, query = parts
            # 带目录的相对路径以仓库为根，避免被 Flask 再套一层 instance。
            if not name.startswith('/') and _has_directory(name):
                return f"{scheme}{(root / name).resolve().as_posix()}{query}"
        return uri
    for directory in ('storage', 'instance'):
        candidate = root / directory / _DEFAULT_NAME
        if candidate.exists():
            return f"sqlite:///{candidate.as_posix()}"
    return f'sqlite:///{_DEFAULT_NAME}'


def resolve_sqlite_db_path(database_uri, repo_root=None, instance_dir=None):
    """返回本地文件路径。内存库与其他驱动没有可供备份的文件。"""
    parts = _sqlite_parts(database_uri)
    if not parts:
        return None
    _, name, query = parts
    options = parse_qs(query[1:])
    if 'uri' in options:
        if 'memory' in options.get('mode', ()):
            return None
        # Flask 识别 file: 相对文件名。特殊 URI、编码路径等无法安全映射时拒绝维护。
        if (options['uri'] != ['true'] or not name.startswith('file:')
                or _has_directory(name) or '%' in name or '#' in name):
            return None
        name = name[5:]
        if name in ('', ':memory:'):
            return None
    if name.startswith('/'):
        return Path(name)
    root = Path(repo_root).resolve() if repo_root is not None else _ROOT
    # Flask 仅将裸文件名放到实例目录下。
    if _has_directory(name):
        return (root / name).resolve()
    instance = Path(instance_dir) if instance_dir is not None else root / 'instance'
    return (instance / name).resolve()

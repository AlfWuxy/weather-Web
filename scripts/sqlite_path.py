"""备份与账号维护只读数据库配置，不加载整份环境或启动应用。"""
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.database_paths import resolve_database_uri, resolve_sqlite_db_path
from scripts.secure_environment import parse_env_value


def _configured_uri(env_file):
    uri = (os.getenv("DATABASE_URI") or "").strip()
    if "DATABASE_URI" in os.environ or not env_file.exists():
        return uri
    # 部署支持单行值，后出现的同名配置优先。其余键只检查引号边界，防止误读跨行内容。
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, raw = line.partition("=")
        if not re.fullmatch(r"(?:export\s+)?(?:DATABASE_URI|'DATABASE_URI')", key.strip()):
            if raw.lstrip().startswith(("'", '"')):
                parse_env_value(raw)
            continue
        if not sep:
            raise ValueError("DATABASE_URI 缺少等号")
        uri = parse_env_value(raw).strip()
        if "${" in uri:
            raise ValueError("含变量的 DATABASE_URI 须通过进程环境传入已展开值")
        if not uri:
            raise ValueError("DATABASE_URI 已配置但值为空")
    return uri


def maintenance_db_path(root, env_file, default_file=None):
    """显式 URI 无法定位文件时拒绝操作，防止回落到另一个库。"""
    uri = _configured_uri(env_file)
    if not uri and default_file:
        return Path(default_file)
    path = resolve_sqlite_db_path(uri or resolve_database_uri(root), root)
    if path is None:
        raise ValueError("仅支持 sqlite 或 sqlite+pysqlite 文件数据库")
    return path


if __name__ == "__main__":
    try:
        print(maintenance_db_path(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]))
    except (OSError, ValueError) as exc:
        print(f"无法解析 DATABASE_URI: {exc}", file=sys.stderr)
        raise SystemExit(2)

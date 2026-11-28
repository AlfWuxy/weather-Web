#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

# 部署脚本通过 VENV_PY 指定解释器。
VENV_PY="${VENV_PY:-}"
if [ -z "$VENV_PY" ]; then
  for CANDIDATE in "$ROOT_DIR/.venv2/bin/python" "$ROOT_DIR/.venv/bin/python" "$ROOT_DIR/venv/bin/python" python3 python; do
    if [ -x "$CANDIDATE" ]; then
      VENV_PY="$CANDIDATE"
      break
    fi
    if command -v "$CANDIDATE" >/dev/null 2>&1; then
      VENV_PY="$(command -v "$CANDIDATE")"
      break
    fi
  done
fi

if [ -z "$VENV_PY" ]; then
  echo "ERROR: cannot find python interpreter (set VENV_PY)." >&2
  exit 2
fi

echo "[server_migrate] using python: $VENV_PY"

# 相对路径的 SQLite 库默认位于 Flask 的 instance 目录。
mkdir -p "$ROOT_DIR/instance"

"$VENV_PY" -u - <<'PY'
from alembic import command
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect

from core.app import create_app, migration_context
from core.extensions import db

app = create_app(register_blueprints=False)
with migration_context(app) as (connection, config):
    print("[server_migrate] db.create_all() (non-destructive)...")
    db.metadata.create_all(bind=connection)
    print("OK: db.create_all")

    print("[server_migrate] check alembic_version...")
    if not inspect(connection).has_table("alembic_version"):
        print("[server_migrate] no alembic_version found; stamping to 0002_schema_fixes (adopt existing schema)")
        command.stamp(config, "0002_schema_fixes")
    else:
        print("[server_migrate] alembic_version exists; skip stamp")

    print("[server_migrate] alembic upgrade head...")
    command.upgrade(config, "head")
    head = ScriptDirectory.from_config(config).get_current_head()
    if MigrationContext.configure(connection).get_current_revision() != head:
        raise SystemExit("database revision does not match migration head")
    print(f"{head} (head)")

    print("[server_migrate] sanity check key tables...")
    needed = {
        "pairs", "daily_status", "community_daily", "short_code_attempts", "debriefs",
        "api_tokens", "usage_events", "alert_deliveries", "location_cache",
    }
    missing = sorted(needed - set(inspect(connection).get_table_names()))
    if missing:
        raise SystemExit("missing tables: " + ", ".join(missing))
print("OK: pilot tables present")
PY

echo "[server_migrate] done"


#!/bin/bash
# 数据库自动备份脚本
# 每天保留30天的备份
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# 项目目录只由脚本位置或显式变量决定，外置 ENV_FILE 不应改变数据库根目录。
PROJECT_DIR="${PROJECT_DIR:-$ROOT_DIR}"
ENV_FILE="${ENV_FILE:-$PROJECT_DIR/.env}"
BACKUP_DIR="${BACKUP_DIR:-$PROJECT_DIR/backups}"
DATE="$(date +%Y%m%d_%H%M%S)"
BACKUP_FILE="$BACKUP_DIR/health_weather_$DATE.db"

parse_sqlite_path() (
    # URI 只经环境传入，避免把连接凭证放进进程参数。
    if [ "$#" -gt 0 ]; then
        export DATABASE_URI="$1"
    fi
    python3 -B "$SCRIPT_DIR/sqlite_path.py" "$PROJECT_DIR" "$ENV_FILE" "${DEFAULT_DB_FILE:-}"
)

protect_backup_directory() {
    # 执行账号必须拥有整个备份树；已有不安全权限会在写入前纠正。
    python3 "$SCRIPT_DIR/backup_privacy.py" "$BACKUP_DIR"
}

usage() {
    echo "用法: $0 [--if-present]" >&2
}

main() {
    local if_present=0
    local DB_FILE

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --if-present) if_present=1 ;;
            -h|--help)
                usage
                return 0
                ;;
            *)
                echo "未知参数: $1" >&2
                usage
                return 2
                ;;
        esac
        shift
    done

    DB_FILE="$(parse_sqlite_path)" || return $?

    if [ -e "$BACKUP_DIR" ] || [ -L "$BACKUP_DIR" ]; then
        protect_backup_directory
    fi

    if [ ! -f "$DB_FILE" ]; then
        if [ "$if_present" -eq 1 ]; then
            echo "未发现源数据库，按 --if-present 跳过备份: $DB_FILE"
            return 0
        fi
        echo "源数据库不存在，拒绝创建空备份: $DB_FILE" >&2
        return 3
    fi

    command -v sqlite3 >/dev/null 2>&1 || {
        echo "缺少 sqlite3 命令，无法执行备份" >&2
        return 127
    }
    command -v gzip >/dev/null 2>&1 || {
        echo "缺少 gzip 命令，无法压缩备份" >&2
        return 127
    }

    protect_backup_directory

    # 随机独占文件避免并发备份碰撞，创建时即为0600。
    BACKUP_FILE="$(python3 - "$BACKUP_DIR" "$DATE" <<'PY'
import os
import sys
import tempfile
fd, path = tempfile.mkstemp(prefix='health_weather_' + sys.argv[2] + '_', suffix='.db', dir=sys.argv[1])
os.fchmod(fd, 0o600)
os.close(fd)
print(path)
PY
)"

    # 创建备份（使用SQLite的.backup命令保证一致性）
    sqlite3 "$DB_FILE" ".backup '$BACKUP_FILE'"
    chmod 600 "$BACKUP_FILE"

    # 压缩备份
    gzip "$BACKUP_FILE"
    chmod 600 "${BACKUP_FILE}.gz"

    echo "[$(date)] 备份完成: ${BACKUP_FILE}.gz"

    # 删除30天前的备份
    find "$BACKUP_DIR" -name "*.gz" -mtime +30 -delete

    # 显示当前备份列表
    echo "当前备份文件:"
    ls -lh "$BACKUP_DIR"/*.gz 2>/dev/null | tail -5
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi

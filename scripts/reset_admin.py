#!/usr/bin/env python3
"""重置 admin 密码"""
import argparse
import getpass
import os
import sqlite3
import sys
from pathlib import Path
from werkzeug.security import generate_password_hash

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.sqlite_path import maintenance_db_path


def _resolve_db_path(cli_db_path):
    if cli_db_path:
        return Path(cli_db_path).expanduser().resolve()

    try:
        env_file = Path(os.getenv('ENV_FILE') or ROOT_DIR / '.env')
        return maintenance_db_path(ROOT_DIR, env_file)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'无法选择 SQLite 数据库: {exc}') from exc


def _resolve_new_password(cli_password):
    if cli_password:
        return cli_password

    env_password = (os.getenv('NEW_ADMIN_PASSWORD') or '').strip()
    if env_password:
        return env_password

    if not os.isatty(0):
        raise RuntimeError('请通过 --password 或 NEW_ADMIN_PASSWORD 提供新密码。')

    first = getpass.getpass('请输入新的 admin 密码: ')
    second = getpass.getpass('请再次输入新的 admin 密码: ')
    if not first:
        raise RuntimeError('新密码不能为空。')
    if first != second:
        raise RuntimeError('两次输入的密码不一致。')
    return first


def main():
    parser = argparse.ArgumentParser(description='重置 admin 密码')
    parser.add_argument('--password', help='直接传入新密码。更推荐使用 NEW_ADMIN_PASSWORD 环境变量或交互输入。')
    parser.add_argument('--db-path', help='显式指定 sqlite 数据库路径。')
    args = parser.parse_args()

    new_password = _resolve_new_password(args.password)
    if len(new_password) < 8:
        raise RuntimeError('新密码长度至少为 8 个字符。')

    db_path = _resolve_db_path(args.db_path)
    if not db_path.exists():
        raise RuntimeError(f'数据库文件不存在: {db_path}')

    try:
        conn = sqlite3.connect(db_path)
    except sqlite3.OperationalError as exc:
        raise RuntimeError(f'无法打开数据库文件: {db_path} ({exc})') from exc
    try:
        cursor = conn.cursor()
        new_hash = generate_password_hash(new_password)
        try:
            cursor.execute('UPDATE users SET password_hash = ? WHERE username = ?', (new_hash, 'admin'))
        except sqlite3.OperationalError as exc:
            raise RuntimeError(f'更新 admin 密码失败，请检查 users 表是否存在: {exc}') from exc
        conn.commit()
        print(f'已重置 admin 密码, 更新行数: {cursor.rowcount}')
    finally:
        conn.close()

    return 0


if __name__ == '__main__':
    raise SystemExit(main())

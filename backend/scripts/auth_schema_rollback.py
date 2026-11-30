"""回滚账号体系新增列（migrations/auto_migrate.py 的加法迁移）。

只删除本次新增的 5 列，不动 users 表原有列，也不修改任何存量数据。
默认 dry-run；加 --apply 才执行，执行前自动把数据库文件复制一份备份。

注意：
- 执行前先退出正在运行的系统（WAL 模式下运行中改表会互相锁住）；
- SQLite 需要 3.35+ 才支持 DROP COLUMN；更低版本会明确拒绝，不会静默跳过；
- 回滚后旧版本代码可继续使用，但强制改密/锁定状态会一并丢失。

用法（在项目根目录）：
    python backend/scripts/auth_schema_rollback.py
    python backend/scripts/auth_schema_rollback.py --apply
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from workspace import get_db_path  # noqa: E402

NEW_COLUMNS = [
    "failed_login_count",
    "locked_until",
    "must_change_password",
    "password_changed_at",
    "last_login_at",
]


def _existing_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(users)")}


def _backup(db_path: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{db_path}.bak.auth_rollback.{stamp}"
    shutil.copy2(db_path, backup_path)
    return backup_path


def rollback(db_path: str, apply: bool) -> int:
    if not os.path.exists(db_path):
        print(f"数据库不存在：{db_path}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(db_path)
    try:
        present = [col for col in NEW_COLUMNS if col in _existing_columns(conn)]
        missing = [col for col in NEW_COLUMNS if col not in present]
        print(f"数据库：{db_path}")
        print(f"待删除列：{present or '（无）'}")
        if missing:
            print(f"已不存在：{missing}")

        if not present:
            print("没有需要回滚的列。")
            return 0
        if not apply:
            print("dry-run：未修改。确认后加 --apply 执行。")
            return 0

        version = sqlite3.sqlite_version_info
        if version < (3, 35, 0):
            print(f"当前 SQLite {sqlite3.sqlite_version} 不支持 DROP COLUMN，"
                  "请升级 SQLite 或改为手工重建 users 表。", file=sys.stderr)
            return 1

        backup_path = _backup(db_path)
        print(f"已备份：{backup_path}")

        for col in present:
            conn.execute(f"ALTER TABLE users DROP COLUMN {col}")
        conn.commit()
        print(f"已删除列：{present}")
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回滚账号体系新增列（默认 dry-run）")
    parser.add_argument("--apply", action="store_true", help="真正执行（会先备份数据库文件）")
    parser.add_argument("--db", default=None, help="指定数据库路径（默认取当前工作区）")
    args = parser.parse_args(argv)
    return rollback(args.db or get_db_path(), args.apply)


if __name__ == "__main__":
    sys.exit(main())

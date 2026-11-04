"""扫描账本里仍是旧格式口令的用户（password_salt IS NULL）— 只读，默认 dry-run。

#199 的兼容分支留着还是删掉，取决于真实账本里还有没有旧格式用户。
本脚本不写库：用 SQLite 的 mode=ro URI 打开，任何写操作都会被 SQLite 直接拒绝。

#235 已按实测（total_users=1、legacy_users=[]）删除兼容分支；脚本作为取证入口继续
保留——历史账本与回放仍要先证明没有旧格式行，才能判断需不需要为新导入做改密引导。

用法：
    python scripts/scan_legacy_password_format.py --workspace "C:/path/to/账本目录"
    python scripts/scan_legacy_password_format.py --db "C:/path/to/inventory.db"
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

DB_FILENAME = "inventory.db"


def resolve_db_path(workspace: str | None, db: str | None) -> Path:
    """定位要扫描的库文件；两个入口都不给则报错，不猜默认值。"""
    if db:
        return Path(db)
    if workspace:
        return Path(workspace) / DB_FILENAME
    raise SystemExit("必须显式指定 --workspace 或 --db，不默认猜真实账本位置。")


def scan(db_path: Path) -> dict:
    """只读统计旧格式用户。库不存在或缺 users 表时报错退出。"""
    if not db_path.exists():
        raise SystemExit(f"库文件不存在：{db_path}")
    uri = f"file:{db_path.as_posix()}?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "users" not in tables:
                raise SystemExit(f"{db_path} 里没有 users 表，可能不是本系统的账本。")
            legacy = [
                {"id": row[0], "username": row[1], "account_id": row[2]}
                for row in conn.execute(
                    "SELECT id, username, account_id FROM users "
                    "WHERE password_salt IS NULL ORDER BY id")
            ]
            total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        raise SystemExit(f"只读打开失败：{exc}")
    return {"db": str(db_path), "total_users": total, "legacy_users": legacy}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="只读扫描旧格式口令用户（#199）")
    parser.add_argument("--workspace", help="账本目录（其下的 inventory.db）")
    parser.add_argument("--db", help="直接指定库文件路径")
    args = parser.parse_args(argv)

    report = scan(resolve_db_path(args.workspace, args.db))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    count = len(report["legacy_users"])
    if count:
        print(f"\n发现 {count} 个旧格式用户（password_salt IS NULL）。")
        print("删兼容分支前必须先给他们做一次强制改密，否则会被锁死在系统外。")
    else:
        print("\n没有旧格式用户，可以删掉 #199 的兼容分支。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

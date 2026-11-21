"""红票级联凭证来源引用迁移入口（默认 dry-run）。

用法：
  python scripts/migrate_337_red_voucher_source.py --db backend/inventory.db
  python scripts/migrate_337_red_voucher_source.py --db backend/inventory.db --apply \
      --confirm-move-id 101 --confirm-move-id 102 --backup-dir backend

安全边界：
- 默认只读审计 + 输出计划，不写库；
- 有 blocker 或未确认候选时拒绝 --apply；
- 只改 account_moves.source_type（sale_return → invoice，且 source_id 必须是
  红票主键），不动 source_id、分录行、余额；
- --apply 前先备份 database 及同目录 -wal/-shm；回退=恢复备份或执行输出的
  rollback SQL。
"""
import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from migrations.red_voucher_source_ref import (  # noqa: E402
    apply_plan, audit_voucher_source, build_plan, dumps, rollback_sql,
)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="红票级联凭证来源迁移（默认 dry-run）")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    parser.add_argument("--apply", action="store_true", help="实际写入；必须逐行确认全部候选")
    parser.add_argument("--confirm-move-id", action="append", default=[], type=int,
                        help="确认待迁移凭证的 id，可重复（每个候选都要确认）")
    parser.add_argument("--backup-dir", default="", help="备份目录（默认数据库同目录）")
    args = parser.parse_args()

    audit = audit_voucher_source(args.db)
    plan = build_plan(audit, args.confirm_move_id)
    output = {
        "mode": "apply" if args.apply else "dry-run",
        "audit_summary": audit["summary"],
        "plan": plan,
    }

    if plan["blockers"]:
        output["result"] = "blocked"
        print(dumps(output))
        print("审计发现 source_id 指向非红字发票的 sale_return 凭证，语义不清，"
              "禁止迁移；请先人工核对。", file=sys.stderr)
        return 2

    if not args.apply:
        output["backup_hint"] = (
            "执行前停止服务，备份 database 及同目录 -wal/-shm；"
            "回退=恢复备份，或执行 rollback_sql；本脚本只改凭证来源类型，"
            "不动 source_id、分录行、余额。"
        )
        output["rollback_sql"] = rollback_sql(plan)
        print(dumps(output))
        return 0

    if not plan["ready"]:
        output["result"] = "needs_confirmation"
        output["pending_confirmation"] = plan["pending_confirmation"]
        print(dumps(output))
        print("存在未确认候选，拒绝执行；请对每个候选凭证用 --confirm-move-id "
              "明确确认后再 --apply。", file=sys.stderr)
        return 3

    db_path = Path(args.db)
    backup_dir = Path(args.backup_dir) if args.backup_dir else db_path.parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{db_path.name}.bak.337_red_voucher.{datetime.now():%Y%m%d_%H%M%S}"
    shutil.copy2(db_path, backup)
    for suffix in ("-wal", "-shm"):
        source = Path(str(db_path) + suffix)
        if source.exists():
            shutil.copy2(source, Path(str(backup) + suffix))
    output["backup"] = str(backup)

    result = apply_plan(db_path, plan)
    output["result"] = result
    output["rollback_sql"] = rollback_sql(plan)
    print(dumps(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

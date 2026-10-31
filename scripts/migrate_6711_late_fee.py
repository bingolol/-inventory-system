"""6711 税收滞纳金科目显示名/旧账业务性质迁移（默认 dry-run）。

用法：
  python scripts/migrate_6711_late_fee.py --db backend/inventory.db
  python scripts/migrate_6711_late_fee.py --db backend/inventory.db --apply \
      --confirm-advance-id 24 --backup-dir backend

安全边界：
- 默认只读审计 + 输出计划，不写库；
- 有任何 blocker 或未确认候选时拒绝 --apply；
- 只改 ledger_accounts.name 和 personal_advances.settled_entity_type，
  不搬余额、不改凭证；
- --apply 前先备份 database 及同目录 -wal/-shm；回退=恢复备份或执行输出的 rollback SQL。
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

from migrations.late_fee_6711 import (  # noqa: E402
    apply_plan, audit_6711, build_plan, dumps, rollback_sql,
)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="6711 税收滞纳金迁移（默认 dry-run）")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    parser.add_argument("--apply", action="store_true", help="实际写入；必须同时确认全部候选")
    parser.add_argument("--confirm-advance-id", action="append", default=[], type=int,
                        help="确认的历史垫付单 id，可重复")
    parser.add_argument("--backup-dir", default="", help="备份目录（默认数据库同目录）")
    args = parser.parse_args()

    audit = audit_6711(args.db)
    plan = build_plan(audit, args.confirm_advance_id)
    output = {
        "mode": "apply" if args.apply else "dry-run",
        "audit_summary": audit["summary"],
        "plan": plan,
    }

    if audit["summary"]["blocker"]:
        output["result"] = "blocked"
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        print("审计发现非滞纳金/来源不清的 6711 行，禁止改名或执行；请先人工报告。", file=sys.stderr)
        return 2

    if not args.apply:
        output["backup_hint"] = (
            "执行前停止服务，备份 database 及同目录 -wal/-shm；"
            "回退=恢复备份，或执行 rollback_sql；本脚本只改显示名/业务性质，不搬余额、不改凭证。"
        )
        output["rollback_sql"] = rollback_sql(plan)
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        return 0

    if not plan["ready"]:
        output["result"] = "needs_confirmation"
        output["pending_confirmation"] = plan["pending_confirmation"]
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        print("存在未确认候选，拒绝执行；请用 --confirm-advance-id 明确确认后再 --apply。", file=sys.stderr)
        return 3

    db_path = Path(args.db)
    backup_dir = Path(args.backup_dir) if args.backup_dir else db_path.parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{db_path.name}.bak.6711_late_fee.{datetime.now():%Y%m%d_%H%M%S}"
    shutil.copy2(db_path, backup)
    for suffix in ("-wal", "-shm"):
        source = Path(str(db_path) + suffix)
        if source.exists():
            shutil.copy2(source, Path(str(backup) + suffix))
    output["backup"] = str(backup)

    result = apply_plan(db_path, plan)
    output["result"] = result
    output["rollback_sql"] = rollback_sql(plan)
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

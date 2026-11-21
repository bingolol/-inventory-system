"""审计/迁移 222104 旧附加税汇总科目（默认只审计，--apply 才写入）。

用法：
  python scripts/migrate_222104.py --ledger-id 1
  python scripts/migrate_222104.py --ledger-id 1 --apply --confirm-account-id <科目行id> \
      --urban 7 --education 3 --local 2 --date 2026-10-31

安全边界：
- 默认只读审计，--apply 才写入；
- --apply 必须用 --confirm-account-id 对审计里的 222104 科目行显式确认，缺确认拒写；
- --apply 前先备份 database 及同目录 -wal/-shm。
"""
import argparse
import json
import shutil
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def main():
    parser = argparse.ArgumentParser(description="222104 历史余额审计/迁移")
    parser.add_argument("--ledger-id", type=int, required=True)
    parser.add_argument("--apply", action="store_true", help="实际写入迁移凭证并停用旧科目")
    parser.add_argument("--confirm-account-id", action="append", default=[], type=int,
                        metavar="ID",
                        help="逐行确认：把审计里要迁移的 222104 科目行 id 显式确认，可重复。"
                             "--apply 时必须确认审计输出的 ledger_account_id，缺确认拒写；"
                             "不接受整账本一键确认")
    parser.add_argument("--urban", default="0", help="城建税拆分金额")
    parser.add_argument("--education", default="0", help="教育费附加拆分金额")
    parser.add_argument("--local", default="0", help="地方教育附加拆分金额")
    parser.add_argument("--date", default="", help="调整凭证日期 YYYY-MM-DD")
    parser.add_argument("--notes", default="", help="迁移备注")
    args = parser.parse_args()

    import database
    from migrations.tax_222104 import audit_222104, apply_222104_migration

    db = database.SessionLocal()
    try:
        audit = audit_222104(db, args.ledger_id)
        output = {"mode": "apply" if args.apply else "audit", "audit": _jsonable(audit)}
        if args.apply:
            # 人证关口（AP-29）：--urban 等拆分金额只证明「金额怎么拆」，
            # 不证明「人看过这一行要迁移」。逐行确认到 ledger_account_id 粒度，
            # 缺确认拒写。关口在备份之前：拒写时不产生备份文件、不写任何分录。
            # 科目不存在时没有可迁移行（apply 为 no-op），不需要确认。
            pending_ids = [audit["ledger_account_id"]] if audit.get("exists") else []
            unconfirmed = sorted(set(pending_ids) - set(args.confirm_account_id))
            if unconfirmed:
                print(json.dumps({
                    "error": "--apply 拒写：222104 迁移行未逐行确认。",
                    "pending_ids": sorted(pending_ids),
                    "unconfirmed_ids": unconfirmed,
                    "hint": "先不带 --apply 看审计输出，再用 --confirm-account-id <科目行id> 确认；"
                            "不接受整账本一键确认",
                }, ensure_ascii=False, indent=2), file=sys.stderr)
                return 2
            backup = Path(str(database.DB_PATH) + f".bak.222104.{datetime.now():%Y%m%d_%H%M%S}")
            shutil.copy2(database.DB_PATH, backup)
            # WAL 模式下必须连同 -wal/-shm 一起备份，单拷 .db 可能漏掉未合并事务
            for suffix in ("-wal", "-shm"):
                source = Path(str(database.DB_PATH) + suffix)
                if source.exists():
                    shutil.copy2(source, Path(str(backup) + suffix))
            output["backup"] = str(backup)

            database.set_maintenance_mode(True)
            try:
                result = apply_222104_migration(
                    db, args.ledger_id,
                    urban=Decimal(args.urban), education=Decimal(args.education),
                    local=Decimal(args.local),
                    move_date=date.fromisoformat(args.date) if args.date else None,
                    notes=args.notes,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                database.set_maintenance_mode(False)
            output["result"] = _jsonable(result)
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        return 0
    finally:
        db.close()


def _jsonable(value):
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, Decimal):
        return str(value)
    return value


if __name__ == "__main__":
    raise SystemExit(main())

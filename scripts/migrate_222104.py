"""审计/迁移 222104 旧附加税汇总科目（默认只审计，--apply 才写入）。

用法：
  python scripts/migrate_222104.py --ledger-id 1
  python scripts/migrate_222104.py --ledger-id 1 --apply --urban 7 --education 3 --local 2 --date 2026-10-31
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
    finally:
        db.close()


def _jsonable(value):
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, Decimal):
        return str(value)
    return value


if __name__ == "__main__":
    main()

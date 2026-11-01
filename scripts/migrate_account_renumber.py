"""审计/迁移科目编号改造（#164）：默认只审计，--apply 才写入。

用法：
  python scripts/migrate_account_renumber.py --ledger-id 1
  python scripts/migrate_account_renumber.py --ledger-id 1 --apply
"""
import argparse
import json
import shutil
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def main():
    parser = argparse.ArgumentParser(description="科目编号改造审计/迁移（4001→3002、4101→3101）")
    parser.add_argument("--ledger-id", type=int, required=True)
    parser.add_argument("--apply", action="store_true", help="实际改编号并补齐缺失科目")
    args = parser.parse_args()

    import database
    from migrations.account_renumber import apply_renumber, audit_renumber

    db = database.SessionLocal()
    try:
        output = {"mode": "apply" if args.apply else "audit"}
        if not args.apply:
            output["audit"] = _jsonable(audit_renumber(db, args.ledger_id))
            print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
            return

        backup = Path(str(database.DB_PATH) + f".bak.renumber.{datetime.now():%Y%m%d_%H%M%S}")
        shutil.copy2(database.DB_PATH, backup)
        # WAL 模式下必须连同 -wal/-shm 一起备份，单拷 .db 可能漏掉未合并事务
        for suffix in ("-wal", "-shm"):
            source = Path(str(database.DB_PATH) + suffix)
            if source.exists():
                shutil.copy2(source, Path(str(backup) + suffix))
        output["backup"] = str(backup)

        database.set_maintenance_mode(True)
        try:
            output["result"] = _jsonable(apply_renumber(db, args.ledger_id))
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            database.set_maintenance_mode(False)
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    finally:
        db.close()


def _jsonable(value):
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    return value


if __name__ == "__main__":
    main()

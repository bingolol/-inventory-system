"""审计/补录纳税人初始身份历史（AP-22 一次性迁移脚本，执行后按现场规则归档或删除）。

默认只审计，--apply 才写入；写入前自动备份数据库并进入维护模式。

用法：
  python scripts/backfill_taxpayer_history.py
  python scripts/backfill_taxpayer_history.py --account-id 1
  python scripts/backfill_taxpayer_history.py --account-id 1 --apply \
    --initial-type small_scale --initial-period 2025-01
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

from errors import BusinessError
from utils.period import validate_period


def _jsonable(value):
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _validate_period(value: str) -> str:
    try:
        validate_period(value)
    except BusinessError as error:
        raise SystemExit(f"期间必须为 YYYY-MM：{value}") from error
    return value


def main():
    parser = argparse.ArgumentParser(description="纳税人初始身份历史审计/补录")
    parser.add_argument("--account-id", type=int, default=None)
    parser.add_argument("--initial-type", choices=("small_scale", "general"), default=None)
    parser.add_argument("--initial-period", default=None, help="初始身份生效期间 YYYY-MM")
    parser.add_argument("--apply", action="store_true", help="实际写入补录记录")
    args = parser.parse_args()
    if (args.initial_type or args.initial_period) and not args.account_id:
        raise SystemExit("指定初始身份时必须同时提供 --account-id")
    if args.initial_period:
        _validate_period(args.initial_period)

    import database
    from services.taxpayer_history import audit_initial_history, backfill_initial_history

    db = database.SessionLocal()
    try:
        output = {"mode": "apply" if args.apply else "audit"}
        if not args.apply:
            if args.account_id:
                output["result"] = backfill_initial_history(
                    db, args.account_id, args.initial_type, args.initial_period, apply=False)
            else:
                output["result"] = audit_initial_history(db)
            print(json.dumps(_jsonable(output), ensure_ascii=False, indent=2))
            return

        backup = Path(str(database.DB_PATH) + f".bak.taxpayer-history.{datetime.now():%Y%m%d_%H%M%S}")
        shutil.copy2(database.DB_PATH, backup)
        for suffix in ("-wal", "-shm"):
            source = Path(str(database.DB_PATH) + suffix)
            if source.exists():
                shutil.copy2(source, Path(str(backup) + suffix))
        output["backup"] = str(backup)

        database.set_maintenance_mode(True)
        try:
            if args.account_id:
                output["result"] = backfill_initial_history(
                    db, args.account_id, args.initial_type, args.initial_period, apply=True)
            else:
                results = []
                for row in audit_initial_history(db):
                    if row["status"] == "auto_backfill":
                        results.append(backfill_initial_history(
                            db, row["account_id"], apply=True))
                    else:
                        results.append(row)
                output["result"] = results
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            database.set_maintenance_mode(False)
        print(json.dumps(_jsonable(output), ensure_ascii=False, indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    main()

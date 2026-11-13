"""存量补账凭证的采购单引用回填（#331）：默认审计，--apply 才写入。

用法：
  python scripts/backfill_move_purchase_order_ref.py
  python scripts/backfill_move_purchase_order_ref.py --apply

审计口径：
- 待回填 = 正向补账凭证（purchase_invoice_supplement 且非冲红）、引用列为 NULL、
  经发票关联（Invoice.related_order_type/related_order_id）可推导采购单。
- 冲突 = 同一采购单推导出 ≥2 张正向补账凭证；有冲突时一律停下报告，
  不代选哪一张是真补账，待人工核对后另行处理。
- --apply 前自动备份数据库（连同 -wal/-shm）。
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


def main():
    parser = argparse.ArgumentParser(
        description="补账凭证 purchase_order_ref 存量回填（默认审计，--apply 才写入）")
    parser.add_argument("--apply", action="store_true", help="实际回填引用列")
    args = parser.parse_args()

    import database
    from migrations.unique_constraints_common import ConstraintConflict
    from migrations.uq_move_supplement_purchase import apply_backfill, audit_backfill, check

    engine = database._engine
    output = {"mode": "apply" if args.apply else "audit",
              "constraint_state": _jsonable(check(engine))}

    if not args.apply:
        output["audit"] = _jsonable(audit_backfill(engine))
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        engine.dispose()
        return

    backup = Path(str(database.DB_PATH) + f".bak.ref-backfill.{datetime.now():%Y%m%d_%H%M%S}")
    shutil.copy2(database.DB_PATH, backup)
    # WAL 模式下必须连同 -wal/-shm 一起备份，单拷 .db 可能漏掉未合并事务
    for suffix in ("-wal", "-shm"):
        source = Path(str(database.DB_PATH) + suffix)
        if source.exists():
            shutil.copy2(source, Path(str(backup) + suffix))
    output["backup"] = str(backup)

    database.set_maintenance_mode(True)
    try:
        output["backfilled"] = apply_backfill(engine)
    except ConstraintConflict as conflict:
        output["blocked"] = True
        output["conflict"] = conflict.details
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        engine.dispose()
        sys.exit(1)
    finally:
        database.set_maintenance_mode(False)
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    engine.dispose()


def _jsonable(value):
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return value


if __name__ == "__main__":
    main()

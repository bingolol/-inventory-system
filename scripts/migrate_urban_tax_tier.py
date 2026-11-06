"""账本级城建税档次迁移（#156）：默认只审计，--apply 才写入且先备份。

背景：accounts 表新增 urban_tax_rate_tier_l3（city / county / other），列非空。
存量账本按市区（city）回填——这是迁移时点的一次性业务口径决定，不是读取期兜底：
读取端拿不到档次会报 TRUTH_SOURCE_FIELD_MISSING，不会按 7% 现算。

用法：
  python scripts/migrate_urban_tax_tier.py                # 审计，只读
  python scripts/migrate_urban_tax_tier.py --apply        # 备份后补列并回填 city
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


def unconfirmed_accounts(pending_ids, confirm_ids) -> list:
    """待回填账本里还没被逐行确认的那些 id（升序）。

    纯函数，便于单测：人证关口的口径是「每一个待改账本都要显式确认」，
    不接受整表一键确认——缺一个就拒写。
    """
    return sorted(set(pending_ids) - set(confirm_ids))


def main():
    parser = argparse.ArgumentParser(description="城建税档次配置审计/迁移（accounts.urban_tax_rate_tier_l3）")
    parser.add_argument("--apply", action="store_true",
                        help="实际补列并把缺失/空值回填为 city（会先备份数据库）")
    parser.add_argument("--confirm-row", action="append", default=[], type=int, metavar="ID",
                        help="逐行确认：把将要回填的账本 id 显式确认，可重复。"
                             "--apply 时必须对**每一个**待回填账本都确认，不接受整表一键确认")
    args = parser.parse_args()

    import database
    import models  # noqa: F401  注册 ORM 元数据
    from enums import URBAN_TAX_RATE_TIER_VALUES
    from migrations import auto_migrate
    from sqlalchemy import inspect, text

    engine = database.get_engine()
    column = "urban_tax_rate_tier_l3"
    output = {"mode": "apply" if args.apply else "audit",
              "allowed_values": list(URBAN_TAX_RATE_TIER_VALUES)}

    if not args.apply:
        cols = {col["name"] for col in inspect(engine).get_columns("accounts")}
        output["column_exists"] = column in cols
        if column not in cols:
            output["rows"] = [{"note": "列不存在，--apply 时会补列并回填 city"}]
            print(json.dumps(output, ensure_ascii=False, indent=2))
            return
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT id, code, name, urban_tax_rate_tier_l3 AS tier FROM accounts ORDER BY id"
            )).mappings().all()
        output["rows"] = [dict(row) for row in rows]
        output["missing"] = [row["id"] for row in rows if row["tier"] in (None, "")]
        output["invalid"] = [row["id"] for row in rows
                             if row["tier"] not in (None, "") and row["tier"] not in URBAN_TAX_RATE_TIER_VALUES]
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return

    # 人证关口：城建税档次直接决定税负（city 7% / county 5% / other 1%），
    # 「回填成 city」只证明这个值合法，不证明操作者看过这几本账会被改成什么。
    # 逐行确认到账本 id 粒度，缺一行就拒写，且必须在备份之前拦下。
    cols = {col["name"] for col in inspect(engine).get_columns("accounts")}
    if column in cols:
        with engine.connect() as conn:
            pending = conn.execute(text(
                "SELECT id FROM accounts "
                "WHERE urban_tax_rate_tier_l3 IS NULL OR urban_tax_rate_tier_l3 = '' "
                "ORDER BY id"
            )).scalars().all()
    else:
        with engine.connect() as conn:
            pending = conn.execute(text("SELECT id FROM accounts ORDER BY id")).scalars().all()
    missing = unconfirmed_accounts(pending, args.confirm_row)
    if missing:
        print(json.dumps({
            "error": "--apply 拒写：还有未逐行确认的账本。",
            "pending_account_ids": sorted(pending),
            "unconfirmed_account_ids": sorted(missing),
            "hint": "先不带 --apply 看审计输出，再对每一个账本 id 用 --confirm-row 确认；"
                    "不接受整表一键确认",
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    backup = Path(str(database.DB_PATH) + f".bak.urban_tier.{datetime.now():%Y%m%d_%H%M%S}")
    shutil.copy2(database.DB_PATH, backup)
    # WAL 模式下必须连同 -wal/-shm 一起备份
    for suffix in ("-wal", "-shm"):
        source = Path(str(database.DB_PATH) + suffix)
        if source.exists():
            shutil.copy2(source, Path(str(backup) + suffix))
    output["backup"] = str(backup)

    database.set_maintenance_mode(True)
    try:
        auto_migrate.run(engine, database.Base)
        with engine.connect() as conn:
            before = conn.execute(text(
                "SELECT id, urban_tax_rate_tier_l3 AS tier FROM accounts ORDER BY id"
            )).mappings().all()
            updated = conn.execute(text(
                "UPDATE accounts SET urban_tax_rate_tier_l3 = 'city' "
                "WHERE urban_tax_rate_tier_l3 IS NULL OR urban_tax_rate_tier_l3 = ''"
            )).rowcount
            conn.commit()
            after = conn.execute(text(
                "SELECT id, urban_tax_rate_tier_l3 AS tier FROM accounts ORDER BY id"
            )).mappings().all()
        invalid = [row["id"] for row in after if row["tier"] not in URBAN_TAX_RATE_TIER_VALUES]
        output["backfilled_rows"] = updated
        output["rows_before"] = [dict(row) for row in before]
        output["rows_after"] = [dict(row) for row in after]
        output["invalid_remaining"] = invalid
    finally:
        database.set_maintenance_mode(False)

    print(json.dumps(output, ensure_ascii=False, indent=2))
    if output["invalid_remaining"]:
        raise SystemExit("存在非法档次，需人工确认后再启用配置")


if __name__ == "__main__":
    main()

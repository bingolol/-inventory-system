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


def main():
    parser = argparse.ArgumentParser(description="城建税档次配置审计/迁移（accounts.urban_tax_rate_tier_l3）")
    parser.add_argument("--apply", action="store_true",
                        help="实际补列并把缺失/空值回填为 city（会先备份数据库）")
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

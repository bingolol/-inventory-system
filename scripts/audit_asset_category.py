"""固定资产/无形资产类别的存量审计与订正（#191，默认 dry-run）。

用法：
  python scripts/audit_asset_category.py --db backend/inventory.db
  python scripts/audit_asset_category.py --db backend/inventory.db --rename 机器=机器设备
  python scripts/audit_asset_category.py --db backend/inventory.db --rename 机器=机器设备 --apply

安全边界：
- 默认只用 SQLite 的 `mode=ro` 打开，读不出写路径——不带 `--apply` 不写任何表；
- 合法值清单取自真相源 `backend/enums.py`，脚本不抄第二份清单；
- `--apply` 前必须给出 `--rename`，且目标值必须落在对应资产类别的合法值内，否则拒绝执行；
- `--apply` 先备份 database 及同目录 -wal/-shm，逐行 UPDATE 并写 operation_logs 留痕，
  输出 rollback_sql；类别是显示口径字段，不参与折旧/摊销计算，改它不动余额、不动凭证。

退出码：0 = 无脏值；1 = 有脏值待处置（或 --apply 已改）；2 = 打不开库、缺表或参数不合法。
"""
import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from enums import ASSET_CATEGORIES, INTANGIBLE_ASSET_CATEGORIES  # noqa: E402
from errors import legal_values_text  # noqa: E402

# (表名, 资产种类标签, 合法值清单, operation_logs.entity_type)
TABLES = (
    ("fixed_assets", "固定资产", ASSET_CATEGORIES, "fixed_asset"),
    ("intangible_assets", "无形资产", INTANGIBLE_ASSET_CATEGORIES, "intangible_asset"),
)


def scan(db_path: Path) -> dict:
    """各类别取值的 distinct 计数，并标出是否在合法值清单内（NULL/空串单列）。"""
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in con.execute(
            "select name from sqlite_master where type='table'")}
        missing = [name for name, *_ in TABLES if name not in tables]
        if missing:
            raise RuntimeError(f"缺少表 {missing}，不是本系统的账本库")
        result = {}
        for table, kind_label, legal, _entity in TABLES:
            rows = con.execute(
                f"""select category, count(*) as n, min(id) as sample_id,
                           group_concat(distinct account_id) as account_ids
                    from {table} group by category order by n desc, category""",
            ).fetchall()
            values, dirty = [], []
            for row in rows:
                value = row["category"]
                entry = {
                    "category": value,
                    "count": row["n"],
                    "sample_id": row["sample_id"],
                    "account_ids": row["account_ids"],
                }
                values.append(entry)
                # 空值不是脏值：类别允许留空（无形资产建卡通道未填过类别）
                if value and value not in legal:
                    dirty.append(entry)
            result[table] = {
                "kind_label": kind_label,
                "legal_values": list(legal),
                "total_rows": sum(row["count"] for row in values),
                "distinct_values": values,
                "dirty_values": dirty,
            }
        return result
    finally:
        con.close()


def _parse_rename(items):
    """`旧值=新值` → (旧值, 新值)；空值或格式不对直接判参数不合法。"""
    mapping = {}
    for item in items:
        old, sep, new = item.partition("=")
        if not sep or not old.strip() or not new.strip():
            raise ValueError(f"--rename 需要写成 旧值=新值，收到的是 {item!r}")
        mapping[old.strip()] = new.strip()
    return mapping


def build_plan(db_path: Path, renames: dict) -> list:
    """按 rename 映射列出将要改的行。

    两类资产的清单各自独立：只有该表真的存在待改行时才判目标值合法性——
    「电子设备→机器设备」只动固定资产，不该因为无形资产清单里没有「机器设备」而整体拒绝。
    """
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    plan = []
    try:
        for table, kind_label, legal, entity_type in TABLES:
            for old, new in renames.items():
                rows = con.execute(
                    f"select id, account_id, category from {table} where category = ?",
                    (old,),
                ).fetchall()
                if not rows:
                    continue
                if new not in legal:
                    raise ValueError(
                        f"{kind_label}类别不能改成 {new!r}，合法值：{legal_values_text(legal)}")
                plan.extend({
                    "table": table, "entity_type": entity_type, "kind_label": kind_label,
                    "id": row["id"], "account_id": row["account_id"], "old": old, "new": new,
                } for row in rows)
        return plan
    finally:
        con.close()


def rollback_sql(plan) -> list:
    return [f"update {item['table']} set category = '{item['old']}' where id = {item['id']};"
            for item in plan]


def apply_plan(db_path: Path, plan, backup_dir: Path) -> dict:
    """写库：备份 → UPDATE → 写 operation_logs 留痕。同一事务内提交，失败即回滚。"""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = backup_dir / f"{db_path.name}.bak.asset_category.{stamp}"
    shutil.copy2(db_path, backup)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            shutil.copy2(sidecar, Path(str(backup) + suffix))

    con = sqlite3.connect(db_path)
    try:
        with con:
            for item in plan:
                con.execute(
                    f"update {item['table']} set category = ?, updated_at = ? where id = ?",
                    (item["new"], datetime.now().isoformat(timespec="seconds"), item["id"]),
                )
                con.execute(
                    """insert into operation_logs
                       (account_id, operation, entity_type, entity_id, detail, operator, created_at)
                       values (?, 'update', ?, ?, ?, 'migration', ?)""",
                    (item["account_id"], item["entity_type"], item["id"],
                     f"资产类别订正（scripts/audit_asset_category.py）："
                     f"{item['old']} → {item['new']}；#191 只紧不松，存量按官方口径改名",
                     datetime.now().isoformat(timespec="seconds")),
                )
        return {"backup": str(backup), "rows_changed": len(plan)}
    finally:
        con.close()


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="资产类别存量审计（默认 dry-run）")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径（必须显式给出）")
    parser.add_argument("--rename", action="append", default=[],
                        help="脏值订正映射 旧值=新值，可重复；不带 --apply 只出计划")
    parser.add_argument("--apply", action="store_true", help="实际写入；必须先备份")
    parser.add_argument("--confirm-row", action="append", default=[], type=int,
                        metavar="ID",
                        help="逐行确认：把计划里要改的行 id 显式确认，可重复。"
                             "--apply 时必须对计划内**每一行**都确认，不接受整表一键确认")
    parser.add_argument("--backup-dir", default="", help="备份目录（默认数据库同目录）")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(json.dumps({"error": f"数据库不存在：{db_path}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    try:
        audit = scan(db_path)
        renames = _parse_rename(args.rename)
        plan = build_plan(db_path, renames) if renames else []
    except (sqlite3.Error, RuntimeError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    dirty_total = sum(len(block["dirty_values"]) for block in audit.values())
    output = {
        "db": str(db_path),
        "mode": "apply" if args.apply else "dry-run",
        "audit": audit,
        "dirty_value_total": dirty_total,
        "rename_plan": plan,
    }
    if args.apply:
        if not plan:
            print(json.dumps({"error": "--apply 需要 --rename 且命中至少一行；"
                                      "无待改行时不写库（含备份）"}, ensure_ascii=False),
                  file=sys.stderr)
            return 2
        # 人证关口：目标值合法只证明「这个值对」，不证明「这几行是人看过要改的」。
        # 逐行确认到 id 粒度，不接受整表一键确认（否则等于没有关口）。
        confirmed = set(args.confirm_row)
        planned_ids = {item["id"] for item in plan}
        missing = planned_ids - confirmed
        if missing:
            print(json.dumps({
                "error": "--apply 拒写：计划内还有未逐行确认的行。",
                "pending_row_ids": sorted(missing),
                "planned_row_ids": sorted(planned_ids),
                "hint": "先不带 --apply 看计划，再对每一行 id 用 --confirm-row 确认；"
                        "不接受整表一键确认（--confirm-all 之类的写法本脚本不支持）",
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2
        backup_dir = Path(args.backup_dir) if args.backup_dir else db_path.parent
        output["applied"] = apply_plan(db_path, plan, backup_dir)
        output["rollback_sql"] = rollback_sql(plan)
    else:
        output["next_steps"] = [
            "脏值订正：先看计划，再签字执行（脚本自带备份与 rollback_sql）：",
            f"  python scripts/audit_asset_category.py --db {db_path} --rename 旧值=新值",
            f"  python scripts/audit_asset_category.py --db {db_path} --rename 旧值=新值 --apply",
            "不订正时按已知清单登记：把脏值与本票「只紧不松」口径一并写进存量说明，"
            "旧值仍可展示、可原样保存，只是不能再改成清单外的值。",
        ]
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    if args.apply:
        return 1 if plan else 0
    return 1 if dirty_total else 0


if __name__ == "__main__":
    raise SystemExit(main())

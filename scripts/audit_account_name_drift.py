"""账本科目名与真相源的一致性审计（#190，默认只读）。

用法：
  python scripts/audit_account_name_drift.py --db <sqlite 路径> [--ledger-id 1]

安全边界：
- 只用 SQLite 的 `mode=ro` 打开，不写任何表，也没有 `--apply`——改名与停用这两件写操作
  各有唯一入口（`scripts/migrate_6711_late_fee.py`、`scripts/migrate_222104.py`），
  本脚本只出「哪几行不一致 + 前后值 + 改名审计轨迹」的证据与在场执行命令。
- 必须显式传 `--db`：不给默认路径，避免误把 `backend/inventory.db` 当目标。

退出码：0 = 无发现；1 = 有名称漂移或未登记孤儿编号；2 = 打不开库或缺表。
"""
import argparse
import json
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from account_codes import (  # noqa: E402
    APPENDIX_UNSEEDED_LABELS,
    CHART_OF_ACCOUNTS,
    LEGACY_ACCOUNT_CODES,
    RETIRED_ACCOUNT_CODES,
)

# 孤儿编号在真相源里的登记处：命中即「已登记历史口径」，不命中才是需要拍板的孤儿。
REGISTERED_SOURCES = (
    ("RETIRED_ACCOUNT_CODES", RETIRED_ACCOUNT_CODES),
    ("LEGACY_ACCOUNT_CODES", LEGACY_ACCOUNT_CODES),
    ("APPENDIX_UNSEEDED_LABELS", APPENDIX_UNSEEDED_LABELS),
)


def _truth_names() -> dict:
    """账套播种的 编号 → 名称（科目名唯一真相源）。"""
    return {code: name for code, name, _atype in CHART_OF_ACCOUNTS}


def _registered_in(code: str):
    """编号在真相源的哪张登记表里。三张表的键/值方向不同（LEGACY 是 名称 → 编号），两头都查。"""
    for source_name, registry in REGISTERED_SOURCES:
        if code in registry or code in registry.values():
            return source_name
    return None


def _columns(con, table: str) -> set:
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def _line_stats(con, ledger_account_id: int, debit_col: str, credit_col: str) -> dict:
    row = con.execute(
        f"""select count(*), coalesce(sum({debit_col}), 0), coalesce(sum({credit_col}), 0)
            from account_move_lines where ledger_account_id = ?""",
        (ledger_account_id,),
    ).fetchone()
    # 金额一律 Decimal：同一对象里 debit/credit 与 balance 必须同格式（两位小数）。
    # float 相减再 round 会把零余额打成 "0.0"，与两位小数的金额口径不一致（G-16）。
    debit, credit = Decimal(str(row[1])), Decimal(str(row[2]))
    return {"voucher_lines": row[0], "debit": str(debit), "credit": str(credit),
            "balance": str((credit - debit).quantize(Decimal("0.01")))}


def _rename_trail(con, tables: dict, ledger_account_id: int, code: str) -> dict:
    """科目行的时间戳 + 两张日志表里指向该行的痕迹（只读取证，不改数据）。"""
    trail = {"operation_logs": [], "audit_logs": [], "code_mentions": []}
    if "operation_logs" in tables:
        trail["operation_logs"] = [
            dict(row) for row in con.execute(
                """select id, operation, entity_type, entity_id, detail, created_at
                   from operation_logs
                   where entity_id = ? and lower(entity_type) like '%account%'
                   order by id""",
                (ledger_account_id,),
            ).fetchall()
        ]
    if "audit_logs" in tables:
        trail["audit_logs"] = [
            dict(row) for row in con.execute(
                """select id, action, entity_type, entity_id, changed_fields, created_at
                   from audit_logs
                   where entity_id = ? and lower(entity_type) like '%account%'
                   order by id""",
                (ledger_account_id,),
            ).fetchall()
        ]
    for table, column in (("operation_logs", "detail"),
                          ("audit_logs", "before_data"), ("audit_logs", "after_data")):
        if table not in tables or column not in _columns(con, table):
            continue
        hits = con.execute(
            f"select count(*) from {table} where {column} like ?", (f"%{code}%",)
        ).fetchone()[0]
        if hits:
            trail["code_mentions"].append({"table": table, "column": column, "count": hits})
    return trail


def scan(db_path: Path, ledger_id: int | None) -> dict:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in con.execute(
            "select name from sqlite_master where type='table'")}
        for required in ("ledger_accounts", "account_move_lines"):
            if required not in tables:
                raise RuntimeError(f"缺少表 {required}，不是本系统的账本库")
        move_cols = _columns(con, "account_move_lines")
        debit_col = "debit_l2" if "debit_l2" in move_cols else "debit"
        credit_col = "credit_l2" if "credit_l2" in move_cols else "credit"
        if debit_col not in move_cols or credit_col not in move_cols:
            raise RuntimeError("account_move_lines 既无 debit_l2/credit_l2 也无 debit/credit")

        truth = _truth_names()
        where, params = "", []
        if ledger_id is not None:
            where, params = "where la.ledger_id = ?", [ledger_id]
        accounts = con.execute(
            f"""select la.id, la.ledger_id, la.code, la.name, la.account_type, la.is_active,
                       la.created_at, la.updated_at
                from ledger_accounts la {where} order by la.ledger_id, la.code""",
            params,
        ).fetchall()

        name_drift, registered_orphans, unregistered_orphans = [], [], []
        consistent = 0
        for row in accounts:
            stats = _line_stats(con, row["id"], debit_col, credit_col)
            base = {
                "ledger_id": row["ledger_id"], "code": row["code"],
                "ledger_name": row["name"], "is_active": bool(row["is_active"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                **stats,
            }
            if row["code"] in truth:
                expected = truth[row["code"]]
                if row["name"] == expected:
                    consistent += 1
                    continue
                base.update({
                    "truth_name": expected,
                    "only_whitespace": row["name"].strip() == expected.strip(),
                    **_rename_trail(con, tables, row["id"], row["code"]),
                })
                name_drift.append(base)
                continue
            entry = {**base, "registered_in": _registered_in(row["code"])}
            (registered_orphans if entry["registered_in"] else unregistered_orphans).append(entry)

        return {
            "db": str(db_path),
            "summary": {
                "ledger_accounts_scanned": len(accounts),
                "consistent": consistent,
                "name_drift": len(name_drift),
                "orphan_registered": len(registered_orphans),
                "orphan_unregistered": len(unregistered_orphans),
            },
            "name_drift": name_drift,
            "orphan_registered": registered_orphans,
            "orphan_unregistered": unregistered_orphans,
        }
    finally:
        con.close()


NEXT_STEPS = [
    "6711 改名（先 dry-run 看计划，签字后 --apply，脚本自带备份与 rollback SQL）：\n"
    "  python scripts/migrate_6711_late_fee.py --db <库路径>\n"
    "  python scripts/migrate_6711_late_fee.py --db <库路径> --apply --backup-dir <目录>",
    "退役编号残行（audit 默认只读；0 余额才停用，非 0 必须给 222110/111/112 拆分）：\n"
    "  python scripts/migrate_222104.py --ledger-id <N>\n"
    "  python scripts/migrate_222104.py --ledger-id <N> --apply --urban <7> --education <3> --local <2>",
    "执行前停止服务；备份含 -wal/-shm 由上述脚本自行处理，回退按输出的 rollback_sql。",
]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="账本科目名与真相源一致性审计（只读）")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径（必须显式给出）")
    parser.add_argument("--ledger-id", type=int, default=None, help="只审指定账套")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(json.dumps({"error": f"数据库不存在：{db_path}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    try:
        result = scan(db_path, args.ledger_id)
    except (sqlite3.Error, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    result["next_steps"] = NEXT_STEPS
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    findings = result["summary"]["name_drift"] + result["summary"]["orphan_unregistered"]
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())

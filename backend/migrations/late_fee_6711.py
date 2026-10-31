"""6711 税收滞纳金：历史来源只读审计。

审计只读 SQLite，不写库。判断规则：
- period_close / year_close：月结/年结结转，属于中性行，不作为业务用途；
- personal_advance：必须同时满足“借方 6711 + 业务性质 tax_late_fee”才算已分类；
  旧账没有业务性质时，只有摘要含“滞纳金/缴款书”才列为待确认候选，不能自动认定；
- 其他来源（处置、盘亏、手工凭证、来源缺失等）：一律列为 blocker，停止改名。

审计结论分三类：
- classified：已明确为税收滞纳金；
- candidate：旧账待人工确认的滞纳金候选（需要 --confirm-advance-id）；
- blocker：非滞纳金或来源不清，必须停下报告，不能靠改名改变经济含义。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

TAX_LATE_FEE_NATURE = "tax_late_fee"
CLOSING_SOURCES = frozenset({"period_close", "year_close"})
LATE_FEE_KEYWORDS = ("滞纳金", "缴款书")


def _decimal(value) -> Decimal:
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


def _iso(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def audit_6711(db_path: str | Path) -> dict:
    """只读审计一个 SQLite 库的 6711 历史来源。"""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"数据库不存在：{path}")
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return _audit_connection(con, str(path))
    finally:
        con.close()


def _audit_connection(con: sqlite3.Connection, db_path: str) -> dict:
    ledgers = {
        row["id"]: {"id": row["id"], "code": row["code"], "name": row["name"]}
        for row in con.execute("select id, code, name from ledgers order by id")
    }
    accounts = [
        dict(row) for row in con.execute(
            "select ledger_id, code, name, is_active from ledger_accounts "
            "where code in ('6701', '6711') order by ledger_id, code"
        )
    ]
    rows = [
        dict(row) for row in con.execute(
            """
            select aml.id as aml_id, am.id as move_id, am.name as move_name,
                   am.date_l1, am.source_model, am.source_id, am.is_reversal,
                   am.reversed_entry_id, la.ledger_id, la.code,
                   aml.debit_l2, aml.credit_l2
            from account_move_lines aml
            join ledger_accounts la on la.id = aml.ledger_account_id
            join account_moves am on am.id = aml.move_id
            where la.code = '6711'
            order by la.ledger_id, am.date_l1, am.id, aml.id
            """
        )
    ]
    pa_ids = sorted({row["source_id"] for row in rows
                     if row["source_model"] == "personal_advance" and row["source_id"]})
    advances = {}
    if pa_ids:
        placeholders = ",".join("?" for _ in pa_ids)
        for row in con.execute(
            "select id, account_id, advance_no, advancer_name, amount_l1, advance_date_l1, "
            "debit_account_code, description, settled_entity_type, is_reversed "
            f"from personal_advances where id in ({placeholders})",
            pa_ids,
        ):
            advances[row["id"]] = dict(row)

    lines = []
    ledger_results = {}
    for row in rows:
        amount = _decimal(row["debit_l2"]) - _decimal(row["credit_l2"])
        source_model = (row["source_model"] or "").strip()
        pa = advances.get(row["source_id"]) if source_model == "personal_advance" else None
        classification, reason = _classify(source_model, pa, amount)
        item = {
            "ledger_id": row["ledger_id"],
            "ledger_code": ledgers.get(row["ledger_id"], {}).get("code", ""),
            "move_id": row["move_id"],
            "move_name": row["move_name"],
            "date": _iso(row["date_l1"]),
            "aml_id": row["aml_id"],
            "debit": str(_decimal(row["debit_l2"])),
            "credit": str(_decimal(row["credit_l2"])),
            "amount": str(amount),
            "source_model": source_model,
            "source_id": row["source_id"],
            "is_reversal": bool(row["is_reversal"]),
            "reversed_entry_id": row["reversed_entry_id"],
            "classification": classification,
            "reason": reason,
            "advance": _advance_summary(pa),
        }
        lines.append(item)
        bucket = ledger_results.setdefault(row["ledger_id"], {
            "ledger_id": row["ledger_id"],
            "ledger_code": ledgers.get(row["ledger_id"], {}).get("code", ""),
            "ledger_name": ledgers.get(row["ledger_id"], {}).get("name", ""),
            "lines": [], "classified": [], "candidate": [], "blocker": [], "closing": [],
            "classified_net": Decimal("0"), "candidate_net": Decimal("0"),
            "blocker_net": Decimal("0"), "closing_net": Decimal("0"),
        })
        bucket["lines"].append(item)
        bucket[classification].append(item)
        bucket[classification + "_net"] += amount

    for bucket in ledger_results.values():
        for key in ("classified_net", "candidate_net", "blocker_net", "closing_net"):
            bucket[key] = str(bucket[key])
        bucket["clean"] = not bucket["blocker"]
        bucket["needs_confirmation"] = bool(bucket["candidate"])
        bucket["decision"] = _decision(bucket)
    return {
        "db_path": db_path,
        "ledgers": list(ledgers.values()),
        "accounts": accounts,
        "ledger_results": list(ledger_results.values()),
        "lines": lines,
        "summary": {
            "ledgers": len(ledger_results),
            "lines": len(lines),
            "classified": sum(len(b["classified"]) for b in ledger_results.values()),
            "candidate": sum(len(b["candidate"]) for b in ledger_results.values()),
            "blocker": sum(len(b["blocker"]) for b in ledger_results.values()),
            "closing": sum(len(b["closing"]) for b in ledger_results.values()),
            "clean": all(b["clean"] for b in ledger_results.values()),
        },
    }


def _classify(source_model: str, pa: dict | None, amount: Decimal) -> tuple[str, str]:
    if source_model in CLOSING_SOURCES:
        return "closing", "月结/年结结转，不构成业务性质"
    if source_model == "personal_advance":
        if not pa:
            return "blocker", "个人垫付来源找不到对应垫付单"
        if pa.get("debit_account_code") != "6711":
            return "blocker", f"垫付单借方科目为 {pa.get('debit_account_code')}，不是 6711"
        if pa.get("settled_entity_type") == TAX_LATE_FEE_NATURE:
            return "classified", "垫付单已明确业务性质为税收滞纳金"
        description = (pa.get("description") or "").strip()
        if not pa.get("settled_entity_type") and any(k in description for k in LATE_FEE_KEYWORDS):
            return "candidate", "旧账未填业务性质，摘要含滞纳金/缴款书，需人工确认"
        return "blocker", "垫付单未明确税收滞纳金业务性质"
    if source_model == "tax_late_fee":
        return "classified", "专用税收滞纳金业务来源"
    if not source_model:
        return "blocker", "凭证没有业务来源，无法确认是否为滞纳金"
    return "blocker", f"6711 出现非滞纳金业务来源：{source_model}"


def _advance_summary(pa: dict | None) -> dict | None:
    if not pa:
        return None
    return {
        "id": pa.get("id"),
        "advance_no": pa.get("advance_no"),
        "advancer_name": pa.get("advancer_name"),
        "amount": str(_decimal(pa.get("amount_l1"))),
        "advance_date": _iso(pa.get("advance_date_l1")),
        "debit_account_code": pa.get("debit_account_code"),
        "settled_entity_type": pa.get("settled_entity_type"),
        "description": pa.get("description") or "",
        "is_reversed": bool(pa.get("is_reversed")),
    }


def _decision(bucket: dict) -> str:
    if bucket["blocker"]:
        return "blocked"
    if bucket["candidate"]:
        return "confirm_candidates_then_rename"
    return "rename_allowed"


def build_plan(result: dict, confirmed_advance_ids=()) -> dict:
    """根据审计结果生成 dry-run 计划；不改库。"""
    confirmed = {int(value) for value in confirmed_advance_ids}
    ledger_codes = {item["id"]: item["code"] for item in result["ledgers"]}
    rename_accounts = []
    for account in result["accounts"]:
        if account["code"] != "6711":
            continue
        rename_accounts.append({
            "ledger_id": account["ledger_id"],
            "ledger_code": ledger_codes.get(account["ledger_id"], ""),
            "code": "6711",
            "old_name": account["name"],
            "new_name": "营业外支出—税收滞纳金",
        })
    backfill = []
    for item in result["lines"]:
        if item["classification"] != "candidate" or not item["advance"]:
            continue
        backfill.append({
            "advance_id": item["advance"]["id"],
            "advance_no": item["advance"]["advance_no"],
            "description": item["advance"]["description"],
            "confirmed": item["advance"]["id"] in confirmed,
        })
    blockers = [item for ledger in result["ledger_results"] for item in ledger["blocker"]]
    pending_confirmation = [item for item in backfill if not item["confirmed"]]
    return {
        "db_path": result["db_path"],
        "rename_accounts": rename_accounts,
        "backfill_advances": backfill,
        "blockers": blockers,
        "pending_confirmation": pending_confirmation,
        "ready": not blockers and not pending_confirmation,
        "balance_changes": False,
        "voucher_changes": False,
    }


def apply_plan(db_path: str | Path, plan: dict) -> dict:
    """执行已确认的计划；只改科目显示名和垫付业务性质，不搬余额、不改凭证。"""
    if not plan.get("ready"):
        raise ValueError("计划未就绪：存在阻断项或未确认候选，拒绝执行")
    path = Path(db_path)
    con = sqlite3.connect(str(path))
    try:
        with con:
            renamed = 0
            for item in plan["rename_accounts"]:
                cur = con.execute(
                    "update ledger_accounts set name = ? "
                    "where ledger_id = ? and code = '6711' and name != ?",
                    (item["new_name"], item["ledger_id"], item["new_name"]),
                )
                renamed += cur.rowcount
            backfilled = 0
            for item in plan["backfill_advances"]:
                if not item.get("confirmed"):
                    raise ValueError(f"垫付单 {item['advance_id']} 未确认，拒绝执行")
                cur = con.execute(
                    "update personal_advances set settled_entity_type = ? "
                    "where id = ? and debit_account_code = '6711' "
                    "and settled_entity_type is null",
                    (TAX_LATE_FEE_NATURE, item["advance_id"]),
                )
                backfilled += cur.rowcount
        return {"renamed_accounts": renamed, "backfilled_advances": backfilled}
    finally:
        con.close()


def rollback_sql(plan: dict) -> list[str]:
    statements = []
    ledger_ids = ",".join(str(item["ledger_id"]) for item in plan["rename_accounts"])
    if ledger_ids:
        statements.append(
            "UPDATE ledger_accounts SET name = '资产处置损失' "
            f"WHERE code = '6711' AND ledger_id IN ({ledger_ids});")
    advance_ids = ",".join(str(item["advance_id"]) for item in plan["backfill_advances"])
    if advance_ids:
        statements.append(
            "UPDATE personal_advances SET settled_entity_type = NULL "
            f"WHERE id IN ({advance_ids});")
    statements.append("-- 或直接恢复执行前备份的 database 及 -wal/-shm 文件")
    return statements


def dumps(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)

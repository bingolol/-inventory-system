"""退货凭证来源审计。只有同账簿、同方向、记账日与含税金额一致且无竞争来源
的红票才可逐行确认。真实退货单保留，孤立标识列缺口，证据冲突阻断。

安全边界：
- 默认只读审计 + 输出计划，不写库；
- --apply 前先备份 database 及同目录 -wal/-shm；回退=恢复备份或 rollback SQL；
- account_moves 挂不可变 UPDATE 触发器（trg_immutable_account_moves），apply
  时临时摘除该触发器、UPDATE 后用 immutable_triggers 的同一生成函数原样重建
  （不手抄触发器 SQL，声明名不与实际安装名分叉），摘除窗口只限本事务；
- 只改 account_moves.source_type，不动 source_id、分录行与余额。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from migrations.immutable_triggers import _immutable_update_triggers

MOVE_SOURCE_TYPE_NEW = "invoice"


def audit_voucher_source(db_path: str | Path) -> dict:
    """只读审计一个 SQLite 库的退货凭证来源。"""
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
    rows = [
        dict(row) for row in con.execute(
            """
            select am.id as move_id, am.ledger_id, am.name as move_name,
                   am.move_type, am.date_l1, am.state, am.source_id,
                   am.is_reversal, am.source_type, i.invoice_no, i.id AS iid,
                   coalesce(pr.id, sr.id) AS doc_id, coalesce(pr.move_id, sr.move_id) AS linked,
                   (i.is_red_invoice = 1 AND i.direction = CASE am.source_type
                       WHEN 'purchase_return' THEN 'in' ELSE 'out' END
                    AND am.move_type = am.source_type AND i.booked_date_l1 = am.date_l1
                    AND abs(i.amount_with_tax_l1) = am.amount_total_l2
                    AND am.is_reversal = 0 AND am.state = 'posted'
                    AND NOT EXISTS (SELECT 1 FROM account_moves other
                        WHERE other.ledger_id = am.ledger_id AND other.source_id = am.source_id
                        AND other.source_type IN ('invoice', am.source_type)
                        AND other.id != am.id AND other.is_reversal = 0)) AS unique_red
            FROM account_moves am
            LEFT JOIN ledgers l ON l.id = am.ledger_id
            LEFT JOIN invoices i ON i.id = am.source_id AND i.account_id IN
                (SELECT id FROM accounts WHERE code = l.code)
            LEFT JOIN purchase_returns pr ON am.source_type = 'purchase_return'
                AND pr.id = am.source_id AND pr.ledger_id = am.ledger_id
            LEFT JOIN sale_returns sr ON am.source_type = 'sale_return'
                AND sr.id = am.source_id AND sr.ledger_id = am.ledger_id
            WHERE am.source_type IN ('sale_return','purchase_return')
            ORDER BY am.id
            """
        )
    ]
    lines = []
    for row in rows:
        gap = False
        if row["doc_id"] is not None:
            if row["linked"] == row["move_id"] or (
                    row["linked"] is None and row["iid"] is None):
                classification, reason = "retained", "同账簿退货单已存在"
            else:
                classification, reason = "blocker", "退货单与凭证或发票证据冲突"
        elif row["iid"] is None:
            classification, reason = "retained", "来源缺口：无对应退货单或同账簿发票"
            gap = True
        elif row["unique_red"]:
            classification, reason = "reclassify", "同账簿红票方向、记账日和金额唯一匹配"
        else:
            classification, reason = "blocker", "红票证据不足或已有同来源凭证，请人工核对"
        lines.append({
            "move_id": row["move_id"],
            "ledger_id": row["ledger_id"],
            "move_name": row["move_name"],
            "move_type": row["move_type"],
            "date": str(row["date_l1"]) if row["date_l1"] is not None else None,
            "state": row["state"],
            "source_model": row["source_type"],
            "source_gap": gap or classification == "blocker",
            "source_id": row["source_id"],
            "is_reversal": bool(row["is_reversal"]),
            "invoice_no": row["invoice_no"],
            "classification": classification,
            "reason": reason,
        })

    buckets = {key: [item for item in lines if item["classification"] == key]
               for key in ("reclassify", "retained", "blocker")}
    return {
        "db_path": db_path,
        "lines": lines,
        "reclassify": buckets["reclassify"],
        "retained": buckets["retained"],
        "blocker": buckets["blocker"],
        "summary": {
            "sale_return_moves": sum(r["source_model"] == "sale_return" for r in lines),
            "purchase_return_moves": sum(r["source_model"] == "purchase_return" for r in lines),
            "source_gaps": sum(r["source_gap"] for r in lines),
            "reclassify": len(buckets["reclassify"]),
            "retained": len(buckets["retained"]),
            "blocker": len(buckets["blocker"]),
            "clean": not any(r["source_gap"] for r in lines),
        },
    }


def build_plan(audit: dict, confirmed_move_ids=()) -> dict:
    """根据审计结果生成迁移计划；不改库。逐行确认关口：每个 reclassify 候选
    都要经 --confirm-move-id 显式确认，未确认即拒绝执行。"""
    confirmed = {int(value) for value in confirmed_move_ids}
    reclassify = [{
        **item,
        "confirmed": item["move_id"] in confirmed,
    } for item in audit["reclassify"]]
    pending_confirmation = [item for item in reclassify if not item["confirmed"]]
    return {
        "db_path": audit["db_path"],
        "reclassify": reclassify,
        "retained": audit["retained"],
        "blockers": audit["blocker"],
        "pending_confirmation": pending_confirmation,
        "ready": not audit["blocker"] and not pending_confirmation,
        "balance_changes": False,
        "line_changes": False,
    }


def _account_move_update_trigger() -> tuple[str, str] | None:
    """从 immutable_triggers 的同一声明里取 account_moves 的不可变触发器。

    按声明名精确取（trg_immutable_account_moves），SQL 用生成函数原文，
    不手抄——声明名与实际安装名分叉会让防线核对误判。
    """
    for trg_name, sql in _immutable_update_triggers():
        if trg_name == "trg_immutable_account_moves":
            return trg_name, sql
    return None


def apply_plan(db_path: str | Path, plan: dict) -> dict:
    """执行已确认的计划：逐行改 source_type。

    account_moves 的不可变 UPDATE 触发器按声明摘除、UPDATE 后原样重建；
    触发器 SQL 取自 migrations.immutable_triggers 的生成函数，不手抄。
    """
    if not plan.get("ready"):
        raise ValueError("计划未就绪：存在阻断项或未确认候选，拒绝执行")
    trigger = _account_move_update_trigger()
    if trigger is None:
        raise RuntimeError("找不到 account_moves 不可变触发器声明，拒绝在无防线状态下写库")
    trg_name, trg_sql = trigger
    path = Path(db_path)
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            live = _audit_connection(con, str(path))
            if live["blocker"] or live["reclassify"] != [
                    {k: v for k, v in item.items() if k != "confirmed"}
                    for item in plan["reclassify"]]:
                raise ValueError("凭证来源证据已变化，请重新审计")
            if not plan["reclassify"]:
                return {"reclassified_moves": 0}
            con.execute(f"DROP TRIGGER IF EXISTS {trg_name}")
            reclassified = 0
            for item in plan["reclassify"]:
                if not item.get("confirmed"):
                    raise ValueError(f"凭证 {item['move_id']} 未确认，拒绝执行")
                cur = con.execute(
                    "update account_moves set source_type = ? "
                    "where id = ? and source_type = ? and source_id = ?",
                    (MOVE_SOURCE_TYPE_NEW, item["move_id"],
                     item["source_model"], item["source_id"]),
                )
                reclassified += cur.rowcount
            con.execute(trg_sql)
        return {"reclassified_moves": reclassified}
    finally:
        con.close()


def rollback_sql(plan: dict) -> list[str]:
    statements = []
    for source in ("sale_return", "purchase_return"):
        move_ids = ",".join(str(int(item["move_id"])) for item in plan["reclassify"]
                            if item["source_model"] == source)
        if move_ids:
            statements.append(f"UPDATE account_moves SET source_type = '{source}' "
                              f"WHERE id IN ({move_ids});")
    statements.append("-- 或直接恢复执行前备份的 database 及 -wal/-shm 文件")
    return statements


def dumps(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)

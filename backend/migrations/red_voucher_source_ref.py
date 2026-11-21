"""红票级联凭证来源引用迁移（#337，默认 dry-run）。

历史红字级联凭证把事实来源写成 sale_return + 红票 id；新口径凭证来源写
invoice（发票族）+ 红票 id（_red_cascade / _cascade 红票冲销写点）。本迁移把
存量里「source_type=sale_return 且 source_id 是红票主键」的凭证对齐到新口径：
- 动机一（票号反查）：trace 票面映射按 source_type+source_id 反查原表，发票族
  映射才能取到红票票号（reports/engine._biz_facts_index）；
- 动机二（幂等键一致）：post_journal 以 (source_model, source_id) 做重复过账
  防御（finance_integration），口径不齐会让同一张红票重建出第二张凭证。

判定规则（只读审计）：
- reclassify：source_id 在 invoices 表且 is_red_invoice=1（红票）→ 改 invoice；
- retained：source_id 不在 invoices 表（退货操作的合成时间戳键，不指向任何
  单据表，另有语义，保持 sale_return，票面反查落显式缺口）；
- blocker：source_id 在 invoices 表但不是红票（蓝票撞号，语义不清，必须停下
  人工核对，不能靠改类型改变经济含义）。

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

MOVE_SOURCE_TYPE_OLD = "sale_return"
MOVE_SOURCE_TYPE_NEW = "invoice"


def audit_voucher_source(db_path: str | Path) -> dict:
    """只读审计一个 SQLite 库的 sale_return 凭证来源。"""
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
                   am.is_reversal
            from account_moves am
            where am.source_type = 'sale_return'
            order by am.id
            """
        )
    ]
    invoice_ids = sorted({row["source_id"] for row in rows if row["source_id"]})
    invoices = {}
    if invoice_ids:
        placeholders = ",".join("?" for _ in invoice_ids)
        for row in con.execute(
            "select id, invoice_no, direction, is_red_invoice "
            f"from invoices where id in ({placeholders})",
            invoice_ids,
        ):
            invoices[row["id"]] = dict(row)

    lines = []
    for row in rows:
        invoice = invoices.get(row["source_id"]) if row["source_id"] else None
        if invoice is None:
            classification, reason = "retained", (
                "source_id 不在发票表：退货操作的合成键，不指向单据表，保持 sale_return")
        elif invoice["is_red_invoice"]:
            classification, reason = "reclassify", (
                f"source_id 是红票 {invoice['invoice_no']}，凭证事实来源是红票本身")
        else:
            classification, reason = "blocker", (
                f"source_id 指向非红字发票 {invoice['invoice_no']}，语义不清，人工核对")
        lines.append({
            "move_id": row["move_id"],
            "ledger_id": row["ledger_id"],
            "move_name": row["move_name"],
            "move_type": row["move_type"],
            "date": str(row["date_l1"]) if row["date_l1"] is not None else None,
            "state": row["state"],
            "source_model": MOVE_SOURCE_TYPE_OLD,
            "source_id": row["source_id"],
            "is_reversal": bool(row["is_reversal"]),
            "invoice_no": invoice["invoice_no"] if invoice else None,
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
            "sale_return_moves": len(lines),
            "reclassify": len(buckets["reclassify"]),
            "retained": len(buckets["retained"]),
            "blocker": len(buckets["blocker"]),
            "clean": not buckets["blocker"],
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
    try:
        with con:
            con.execute(f"DROP TRIGGER IF EXISTS {trg_name}")
            reclassified = 0
            for item in plan["reclassify"]:
                if not item.get("confirmed"):
                    raise ValueError(f"凭证 {item['move_id']} 未确认，拒绝执行")
                cur = con.execute(
                    "update account_moves set source_type = ? "
                    "where id = ? and source_type = ? and source_id = ?",
                    (MOVE_SOURCE_TYPE_NEW, item["move_id"],
                     MOVE_SOURCE_TYPE_OLD, item["source_id"]),
                )
                reclassified += cur.rowcount
            con.execute(trg_sql)
        return {"reclassified_moves": reclassified}
    finally:
        con.close()


def rollback_sql(plan: dict) -> list[str]:
    move_ids = ",".join(str(item["move_id"]) for item in plan["reclassify"])
    statements = []
    if move_ids:
        statements.append(
            "UPDATE account_moves SET source_type = 'sale_return' "
            f"WHERE id IN ({move_ids});")
    statements.append("-- 或直接恢复执行前备份的 database 及 -wal/-shm 文件")
    return statements


def dumps(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)

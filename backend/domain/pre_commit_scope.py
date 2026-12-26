"""事务内受影响对象收集（uow 提交前检查的底层基础设施）。

只把本次事务 flush 过的受管对象标识记到 session.info；不做查询、不依赖上层，
由 uow 最外层开启收集并在提交前交给命令层接线的提交前检查。
"""
from __future__ import annotations

TOUCHED_KEY = "_uow_touched"

# 纳入提交前核对的对象表；日志/审计/主数据不触发核对。
TRACKED_TABLES = frozenset({
    "sale_orders",
    "sale_items",
    "purchase_orders",
    "purchase_items",
    "sale_returns",
    "sale_return_items",
    "purchase_returns",
    "stock_moves",
    "inventory",
    "return_allocations",
    "receipts",
    "payments",
    "bank_accounts",
    "bank_transactions",
    "cash_flow_transactions",
    "opening_balances",
    "expenses",
    "invoices",
    "invoice_items",
    "account_moves",
    "account_move_lines",
    "fixed_assets",
    "fixed_asset_depreciations",
})


def reset_touched(db) -> None:
    db.info[TOUCHED_KEY] = {}


def clear_touched(db) -> None:
    db.info.pop(TOUCHED_KEY, None)


def note_flush(session) -> None:
    """SQLAlchemy after_flush 回调：把本次事务写入的受管对象记到 session.info。"""
    touched = session.info.get(TOUCHED_KEY)
    if touched is None:
        return
    for bucket, is_delete in (
        (session.new, False),
        (session.dirty, False),
        (session.deleted, True),
    ):
        for obj in bucket:
            table = getattr(obj, "__tablename__", None)
            if table not in TRACKED_TABLES:
                continue
            obj_id = getattr(obj, "id", None)
            if obj_id is None:
                continue
            entry = touched.setdefault(table, {"ids": set(), "deleted": set()})
            entry["ids"].add(int(obj_id))
            if is_delete:
                entry["deleted"].add(int(obj_id))

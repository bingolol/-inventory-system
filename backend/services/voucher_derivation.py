"""生效凭证与级联订单推导的共用口径（提交前检查与独立核对共用，避免双改）。"""
from models_finance import AccountMove
from typing import Iterable, Optional
from sqlalchemy.orm import Session

import models
from operation_result import EntityType


def effective_originals(moves: list, reversed_ids: Optional[set] = None) -> list:
    """未被冲红凭证抵消的正向凭证；未传 reversed_ids 时从 moves 自身推导。"""
    if reversed_ids is None:
        reversed_ids = {
            move.reversed_entry_id
            for move in moves
            if move.is_reversal and move.reversed_entry_id
        }
    return [
        move for move in moves
        if not move.is_reversal and move.id not in reversed_ids
    ]


def is_cascade_order(db, account_id: int, order_id: int, order_kind: str) -> bool:
    """订单是否被红字发票级联冲红（按单查询，供提交前检查逐单判断）。"""
    reverse_type = f"{order_kind}_reversal"
    move = db.query(models.StockMove.id).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == reverse_type,
        models.StockMove.ref_source_id == order_id,
        models.StockMove.cause_source_type == EntityType.INVOICE.value,
    ).first()
    if move is not None:
        return True
    red_invoice = db.query(models.Invoice.id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.is_red_invoice == True,  # noqa: E712
        models.Invoice.related_order_type == order_kind,
        models.Invoice.related_order_id == order_id,
    ).first()
    if red_invoice is not None:
        return True
    # 无行红票只填 related_original_invoice_id 时不带订单关联：沿原票回溯到本单，
    # 红票冲了挂在本单的原票即属级联冲红（原单状态保留，凭证与库存由级联冲回）。
    red_original_ids = db.query(models.Invoice.related_original_invoice_id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.is_red_invoice == True,  # noqa: E712
        models.Invoice.related_original_invoice_id.isnot(None),
    )
    return db.query(models.Invoice.id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.id.in_(red_original_ids),
        models.Invoice.related_order_type == order_kind,
        models.Invoice.related_order_id == order_id,
    ).first() is not None


def detect_cascade_order_keys(db, account_id: Optional[int],
                              stock_moves: Iterable) -> set:
    """批量推导本账本被红字发票级联冲红的订单键（供独立核对一次加载后判断）。"""
    keys = set()
    for move in stock_moves:
        if move.cause_source_type != EntityType.INVOICE.value or not move.ref_source_id:
            continue
        if move.source_type == f"{EntityType.SALE_ORDER.value}_reversal":
            keys.add((EntityType.SALE_ORDER.value, move.ref_source_id))
        elif move.source_type == f"{EntityType.PURCHASE_ORDER.value}_reversal":
            keys.add((EntityType.PURCHASE_ORDER.value, move.ref_source_id))
    if account_id:
        red_invoices = db.query(models.Invoice).filter(
            models.Invoice.account_id == account_id,
            models.Invoice.is_red_invoice == True,  # noqa: E712
        ).all()
        for invoice in red_invoices:
            if invoice.related_order_type in (
                EntityType.SALE_ORDER.value, EntityType.PURCHASE_ORDER.value
            ) and invoice.related_order_id:
                keys.add((invoice.related_order_type, invoice.related_order_id))
    return keys


def find_reversible_original_move(
    db: Session, ledger_id: int, source_type: str, source_id: int, *,
    force: bool = False,
) -> Optional[AccountMove]:
    """找出当前可被冲红的正向原凭证；已冲红/无可冲凭证返回 None。

    force=True 时允许冲红重建后的最新正向凭证；若最近一条仍是冲红凭证，
    说明没有新的正向凭证可冲，返回 None，避免重复冲红同一张原凭证。
    """
    posted = db.query(AccountMove).filter(
        AccountMove.state == "posted",
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
    )
    existing_reversal = posted.filter(
        AccountMove.is_reversal == True,
    ).order_by(AccountMove.id.desc()).first()
    if existing_reversal and not force:
        return None

    orig_query = posted.filter(AccountMove.is_reversal == False)
    if force:
        original = orig_query.order_by(AccountMove.id.desc()).first()
        if original is not None and existing_reversal is not None \
                and existing_reversal.id > original.id:
            return None
        return original
    return orig_query.first()

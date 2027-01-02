"""不可变成功回执与当前原单/凭证状态分离；只读核对，不决定业务金额。"""
from decimal import Decimal, InvalidOperation

import models
from enums import AccountMoveState, OrderStatus, ENUM_LABELS
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType
from services.accounting_periods import get_ledger
from services.reversal_status import receipt_is_reversed
from services.voucher_derivation import effective_originals


REQUEST_OPERATION = "record_request"
REQUEST_KINDS = {
    EntityType.SALE_ORDER.value: "no_invoice_sale_request_v1",
    EntityType.PURCHASE_ORDER.value: "no_invoice_purchase_request_v1",
}
_POSTING_LABELS = {
    "posted": "当前凭证已过账",
    "reversed": "当前原凭证已冲红",
    "not_posted": "当前未过账",
    "needs_review": "当前凭证链待核对",
}


def original_request_history(db, account_id: int, kind: str, order_id: int):
    """旧库没有原请求记录时显式返回未知；损坏或重复记录不能任选一条。"""
    rows = db.query(models.OperationLog.business_source).filter_by(
        account_id=account_id, entity_type=kind, entity_id=order_id,
        operation=REQUEST_OPERATION).all()
    if not rows:
        return None
    source = rows[0][0] if len(rows) == 1 else None
    if not isinstance(source, dict) or source.get("kind") != REQUEST_KINDS[kind]:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "原请求审计记录不完整或冲突，请核对原单，不能重新登记"})
    return source


def make_original_receipt(order, kind: str) -> dict:
    """首次成功时只保存最小审计回执；不是之后读取账面金额的真相源。"""
    return {
        "order_id": order.id, "order_no": order.order_no,
        "total_price": format(order.total_price_l1, "f"),
        "tax_amount": format(order.tax_amount_l1, "f"),
        "inventory_account_code": order.inventory_account_code_l3
        if kind == EntityType.PURCHASE_ORDER.value else None,
        "original_order_status": order.status,
    }


def read_original_receipt(db, order, kind: str):
    """历史缺少成功金额快照时保留 unknown；禁止用当前可变金额重构当初回执。"""
    source = original_request_history(db, order.account_id, kind, order.id)
    if source is None or "original_receipt" not in source:
        return None
    raw = source["original_receipt"]
    try:
        if (not isinstance(raw, dict)
                or type(raw["order_id"]) is not int or raw["order_id"] != order.id
                or not isinstance(raw["order_no"], str) or not raw["order_no"]
                or not isinstance(raw["original_order_status"], str)
                or not all(isinstance(raw[key], str)
                           and Decimal(raw[key]).is_finite() for key in ("total_price", "tax_amount"))
                or (raw["inventory_account_code"] is not None
                    and not isinstance(raw["inventory_account_code"], str))):
            raise ValueError("invalid success receipt")
        return raw
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "原成功回执损坏，请人工核对原单，不得另录"}) from error


def _posted_chain(db, account_id: int, kind: str, entity_id: int, *,
                  can_be_unposted: bool = False) -> dict:
    ledger = get_ledger(db, account_id)
    rows = [] if ledger is None else db.query(AccountMove).filter_by(
        ledger_id=ledger.id, source_type=kind, source_id=entity_id, state=AccountMoveState.POSTED).all()
    originals = [move for move in rows if not move.is_reversal]
    reversals = [move for move in rows if move.is_reversal]
    original_ids = {move.id for move in originals}
    reversal_targets = [move.reversed_entry_id for move in reversals]
    live = effective_originals(rows)
    if (any(target not in original_ids for target in reversal_targets)
            or len(reversal_targets) != len(set(reversal_targets)) or len(live) > 1):
        status = "needs_review"
    elif len(live) == 1:
        status = "posted"
    elif originals and reversals:
        status = "reversed"
    elif can_be_unposted and not rows:
        status = "not_posted"
    else:
        status = "needs_review"
    return {
        "posting_status": status, "posting_status_label": _POSTING_LABELS[status],
        "effective_move_ids": sorted(move.id for move in live),
        "reversal_move_ids": sorted(move.id for move in reversals),
    }


def current_order_state(db, order, kind: str) -> dict:
    """独立向当前原单和已过账凭证链回读，不将旧成功回执解释为当前仍入账。"""
    may_be_unposted = order.status in (
        OrderStatus.PENDING, OrderStatus.SUSPENDED, OrderStatus.CANCELLED)
    chain = _posted_chain(db, order.account_id, kind, order.id,
                          can_be_unposted=may_be_unposted)
    if (order.status == OrderStatus.CANCELLED and chain["posting_status"] == "posted"):
        chain.update(posting_status="needs_review",
                     posting_status_label=_POSTING_LABELS["needs_review"])
    return {
        "order_status": order.status, "order_status_label": ENUM_LABELS["order_status"].get(order.status, "订单状态待核对"),
        "order_no": order.order_no, "payment_status": order.payment_status,
        "total_price": format(order.total_price_l1, "f"),
        "tax_amount": format(order.tax_amount_l1, "f"),
        **chain,
    }


def current_atomic_receipt_state(db, account_id: int, sale, original: dict) -> dict:
    """组合回执当前销售、收款分别核对；不能用银行金额猜关联或冲销。"""
    receipt = db.query(models.Receipt).filter_by(
        account_id=account_id, id=original["receipt_id"]).one_or_none()
    if (receipt is None or receipt.settled_entity_type != EntityType.SALE_ORDER.value
            or receipt.settled_entity_id != sale.id
            or receipt.bank_transaction_id != original["bank_transaction_id"]):
        return {"sale": current_order_state(db, sale, EntityType.SALE_ORDER.value),
                "receipt": {"receipt_id": original["receipt_id"],
                            "posting_status": "needs_review",
                            "posting_status_label": _POSTING_LABELS["needs_review"],
                            "is_reversed": None}}
    chain = _posted_chain(db, account_id, EntityType.RECEIPT.value, receipt.id)
    is_reversed = receipt_is_reversed(db, receipt)
    if (is_reversed and chain["posting_status"] == "posted"):
        chain.update(posting_status="needs_review",
                     posting_status_label=_POSTING_LABELS["needs_review"])
    return {"sale": current_order_state(db, sale, EntityType.SALE_ORDER.value),
            "receipt": {"receipt_id": receipt.id, "is_reversed": is_reversed, **chain}}

"""退货累计分摊（#104）：每次金额 = 累计应冲回 − 以前已冲回。

金额计算统一走 AccountingEngine；本模块只负责取历史分摊、幂等和落库。
"""
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

import models
from accounting_engine import AccountingEngine
from errors import BusinessError, ErrorCode
from source_ref import SourceRef


def new_return_source(db, doc, kind):
    """新退货单不能复用历史上尚未核实来源的同号凭证。"""
    db.add(doc)
    db.flush()
    ref = SourceRef.document(kind, doc.id)
    if db.query(models.AccountMove.id).filter_by(
            ledger_id=doc.ledger_id, source_type=ref.source_type, source_id=ref.source_id).first():
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": f"退货单编号与历史凭证来源冲突，请核对来源 {ref.source_type} #{doc.id}"})
    return ref


def _d(value) -> Decimal:
    if value is None:
        return Decimal("0")
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _prior_from_reversal_moves(db: Session, account_id: int, order_type: str,
                               order_id: int, product_id: int) -> tuple:
    """无分摊记录时的历史兼容：从已存在的反向流水重建已退数量和成本。"""
    rows = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == f"{order_type}_reversal",
        models.StockMove.ref_source_id == order_id,
        models.StockMove.product_id == product_id,
    ).all()
    from domain.stock_valuation import sum_abs_cost
    quantity = sum((abs(_d(row.quantity_l1)) for row in rows), Decimal("0"))
    cost = sum_abs_cost(rows)
    return quantity, cost


def prior_allocation(db: Session, account_id: int, order_type: str, order_id: int,
                     product_id: int) -> dict:
    query = db.query(models.ReturnAllocation).filter(
        models.ReturnAllocation.account_id == account_id,
        models.ReturnAllocation.order_type == order_type,
        models.ReturnAllocation.order_id == order_id,
        models.ReturnAllocation.product_id == product_id,
    )
    rows = query.all()
    if rows:
        return {
            "quantity": sum((_d(row.quantity) for row in rows), Decimal("0")),
            "cost": sum((_d(row.current_cost) for row in rows), Decimal("0")),
            "tax": sum((_d(row.current_tax) for row in rows), Decimal("0")),
            "source": "allocation",
        }
    quantity, cost = _prior_from_reversal_moves(
        db, account_id, order_type, order_id, product_id)
    return {"quantity": quantity, "cost": cost, "tax": None, "source": "stock_moves"}


def prepare_return(
    db: Session,
    *,
    account_id: int,
    order_type: str,
    order_id: int,
    product_id: int,
    return_type: str,
    return_date,
    quantity,
    original_quantity,
    original_cost,
    original_tax,
    basis: Optional[dict] = None,
) -> models.ReturnAllocation:
    """先计算分摊，单据金额齐备并取得主键后再写入。"""
    original_quantity = _d(original_quantity)
    quantity = _d(quantity)
    original_cost = _d(original_cost)
    original_tax = _d(original_tax)
    prior = prior_allocation(
        db, account_id, order_type, order_id, product_id)
    cumulative_quantity = _d(prior["quantity"]) + quantity
    if cumulative_quantity > original_quantity:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"累计退货数量 {cumulative_quantity} 超过原数量 {original_quantity}；"
                "请核对已退货记录"
            )},
        )

    engine = AccountingEngine()
    prior_cost = _d(prior["cost"])
    if prior["tax"] is None:
        prior_tax = engine.cumulative_return_target(
            original_tax, original_quantity, _d(prior["quantity"]))
    else:
        prior_tax = _d(prior["tax"])
    amounts = engine.calculate_return_amounts(
        original_cost=original_cost,
        original_tax=original_tax,
        original_quantity=original_quantity,
        cumulative_quantity=cumulative_quantity,
        prior_cost=prior_cost,
        prior_tax=prior_tax,
    )
    target_cost = amounts.target_cost
    current_cost = amounts.current_cost
    if current_cost < 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"历史已冲回成本 {prior_cost} 超过本次累计应冲回 {target_cost}；"
                "请核对此前退货分摊"
            )},
        )

    target_tax = amounts.target_tax
    current_tax = amounts.current_tax
    if current_tax < 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"历史已冲回税额 {prior_tax} 超过本次累计应冲回 {target_tax}；"
                "请核对此前退货分摊"
            )},
        )

    record = models.ReturnAllocation(
        account_id=account_id,
        order_type=order_type,
        order_id=order_id,
        product_id=product_id,
        return_type=return_type,
        return_date=return_date,
        quantity=quantity,
        original_quantity=original_quantity,
        cumulative_quantity=cumulative_quantity,
        original_cost=original_cost,
        prior_cost=prior_cost,
        current_cost=current_cost,
        original_tax=original_tax,
        prior_tax=prior_tax,
        current_tax=current_tax,
        basis_json={
            "method": "cumulative_target_minus_prior",
            "original_cost": str(original_cost),
            "original_tax": str(original_tax),
            "original_quantity": str(original_quantity),
            "cumulative_quantity": str(cumulative_quantity),
            "target_cost": str(target_cost),
            "prior_cost": str(prior_cost),
            "target_tax": str(target_tax),
            "prior_tax": str(prior_tax),
            "rounding": "ROUND_HALF_UP/0.01",
            "prior_source": prior["source"],
            **(basis or {}),
        },
    )
    return record


def allocate_return(db: Session, *, account_id: int, order_type: str, order_id: int,
                    product_id: int, return_type: str, return_id: int, **amounts):
    """同单据同商品重复分摊只返回一次，退货单与红票各自编号。"""
    existing = db.query(models.ReturnAllocation).filter_by(
        account_id=account_id, order_type=order_type, order_id=order_id,
        product_id=product_id, return_type=return_type, return_id=return_id,
    ).one_or_none()
    if existing is not None:
        return existing
    record = prepare_return(
        db, account_id=account_id, order_type=order_type, order_id=order_id,
        product_id=product_id, return_type=return_type, **amounts)
    record.return_id = return_id
    db.add(record)
    db.flush()
    return record

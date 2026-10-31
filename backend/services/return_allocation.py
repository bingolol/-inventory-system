"""退货累计分摊（#104）：每次金额 = 累计应冲回 − 以前已冲回。"""
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy.orm import Session

import models
from errors import BusinessError, ErrorCode
from utils import Q2


def _d(value) -> Decimal:
    if value is None:
        return Decimal("0")
    return value if isinstance(value, Decimal) else Decimal(str(value))


def cumulative_target(original_total, original_quantity, cumulative_quantity) -> Decimal:
    original_total = _d(original_total)
    original_quantity = _d(original_quantity)
    cumulative_quantity = _d(cumulative_quantity)
    if original_quantity <= 0:
        return Decimal("0.00")
    return (original_total * cumulative_quantity / original_quantity).quantize(Q2, rounding=ROUND_HALF_UP)


def _prior_from_reversal_moves(db: Session, account_id: int, order_type: str,
                               order_id: int, product_id: int) -> tuple:
    """无分摊记录时的历史兼容：从已存在的反向流水重建已退数量和成本。"""
    rows = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == f"{order_type}_reversal",
        models.StockMove.ref_source_id == order_id,
        models.StockMove.product_id == product_id,
    ).all()
    quantity = sum((abs(_d(row.quantity_l1)) for row in rows), Decimal("0"))
    cost = sum((abs(_d(row.total_cost_l2)) for row in rows), Decimal("0"))
    return quantity, cost


def prior_allocation(db: Session, account_id: int, order_type: str, order_id: int,
                     product_id: int, exclude_return_id: Optional[int] = None) -> dict:
    query = db.query(models.ReturnAllocation).filter(
        models.ReturnAllocation.account_id == account_id,
        models.ReturnAllocation.order_type == order_type,
        models.ReturnAllocation.order_id == order_id,
        models.ReturnAllocation.product_id == product_id,
    )
    if exclude_return_id is not None:
        query = query.filter(models.ReturnAllocation.return_id != exclude_return_id)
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


def allocate_return(
    db: Session,
    *,
    account_id: int,
    order_type: str,
    order_id: int,
    product_id: int,
    return_id: int,
    return_date,
    quantity,
    original_quantity,
    original_cost,
    original_tax,
    basis: Optional[dict] = None,
) -> models.ReturnAllocation:
    """写一条分摊记录；同一来源幂等返回已有记录。"""
    existing = db.query(models.ReturnAllocation).filter(
        models.ReturnAllocation.account_id == account_id,
        models.ReturnAllocation.order_type == order_type,
        models.ReturnAllocation.order_id == order_id,
        models.ReturnAllocation.product_id == product_id,
        models.ReturnAllocation.return_id == return_id,
    ).first()
    if existing:
        return existing

    original_quantity = _d(original_quantity)
    quantity = _d(quantity)
    original_cost = _d(original_cost)
    original_tax = _d(original_tax)
    prior = prior_allocation(
        db, account_id, order_type, order_id, product_id, exclude_return_id=return_id)
    cumulative_quantity = _d(prior["quantity"]) + quantity
    if cumulative_quantity > original_quantity:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"累计退货数量 {cumulative_quantity} 超过原数量 {original_quantity}；"
                "请核对已退货记录"
            )},
        )

    target_cost = cumulative_target(original_cost, original_quantity, cumulative_quantity)
    prior_cost = _d(prior["cost"])
    current_cost = (target_cost - prior_cost).quantize(Q2)
    if current_cost < 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"历史已冲回成本 {prior_cost} 超过本次累计应冲回 {target_cost}；"
                "请核对此前退货分摊"
            )},
        )

    if prior["tax"] is None:
        prior_tax = cumulative_target(
            original_tax, original_quantity, _d(prior["quantity"]))
    else:
        prior_tax = _d(prior["tax"])
    target_tax = cumulative_target(original_tax, original_quantity, cumulative_quantity)
    current_tax = (target_tax - prior_tax).quantize(Q2)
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
        return_id=return_id,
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
    db.add(record)
    db.flush()
    return record

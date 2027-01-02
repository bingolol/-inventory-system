from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from database import get_db
from errors import BusinessError, ErrorCode
from account_dep import get_account_id, get_operator
from dependencies import Pagination, DateRange
from utils import Q2, get_or_404
from utils.price import ROUND_HALF_UP
import schemas, crud
from commands.base import dispatch
from routers._commands import write_command_batch
from commands.orders import (
    DeleteOrder, can_edit_order,
    CancelOrder,
    UpdateOrderItems,
    UpdateOrderFields, ReturnOrder, validate_order_update,
    ConfirmSuspendedOrder,
    CreateNoInvoicePurchase, audit_rejected_no_invoice,
)
from enums import (
    OrderCancelCashHandling, OrderStatus, OrderSourceKind, OrderType,
    PURCHASE_DEDUCTION_NOT_DEDUCTIBLE,
)
from operation_result import OperationResult, EntityType, OperationType
from crud.invoice_linkage import has_invoice as linkage_has_invoice, bulk_has_invoice

import models
from routers.no_invoice_attempts import build_no_invoice_attempt_router

router = APIRouter()
router.include_router(build_no_invoice_attempt_router(
    entry="purchase", command=CreateNoInvoicePurchase, schema=schemas.NoInvoicePurchaseCreate,
    order_model=models.PurchaseOrder, audit_rejection=audit_rejected_no_invoice,
))


def _purchase_master_name(db, order, model, identity, label):
    """The actual non-null historical master must belong to this purchase ledger."""
    try:
        return get_or_404(db, model, identity, order.account_id).name
    except BusinessError as error:
        # utils.get_or_404 has the existing supplier-specific message under
        # ORDER_NOT_FOUND, rather than a standalone supplier enum response.
        is_missing_master = ((model is models.Product and error.code == ErrorCode.PRODUCT_NOT_FOUND)
                             or (model is models.Supplier and error.code == ErrorCode.ORDER_NOT_FOUND))
        if not is_missing_master:
            raise
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
            "details": f"采购单 #{order.id} 原{label}主档归属无法在本账核实，请核对历史关联",
        }) from None


def _build_purchase_out(db, order, invoiced: bool = False):
    items = []
    for item in order.items:
        items.append(schemas.PurchaseItemOut(
            id=item.id,
            product_id=item.product_id,
            product_name=_purchase_master_name(db, order, models.Product, item.product_id, "商品"),
            quantity=item.quantity_l1,
            unit_price=item.unit_price_l1,
            tax_rate=item.tax_rate_l1,
            total_price=item.total_price_l1,
            tax_amount=item.tax_amount_l1,
            amount_with_tax=item.amount_with_tax_l1,
            notes=item.notes or "",
        ))
    return schemas.PurchaseOrderOut(
        id=order.id,
        can_edit=can_edit_order(db, order),
        order_no=order.order_no,
        supplier_id=order.supplier_id,
        supplier_name=(_purchase_master_name(db, order, models.Supplier, order.supplier_id, "供应商")
                       if order.supplier_id is not None else None),
        order_type=order.order_type if order.order_type is not None else OrderType.RETAIL,
        total_price=order.total_price_l1,
        payment_method=order.payment_method,
        payment_status=order.payment_status,
        status=order.status,
        has_invoice=invoiced,
        source_type=order.source_type,
        # 无票采购不产生进项税，抵扣状态是事实；发票驱动采购不在此猜（见 schema 注释）
        deduction_status=(PURCHASE_DEDUCTION_NOT_DEDUCTIBLE
                          if order.source_type == OrderSourceKind.NO_INVOICE else None),
        evidence=order.evidence,
        notes=order.notes,
        image_url=order.image_url or "",
        business_date=order.purchase_date_l1,
        created_at=order.created_at,
        items=items
    )


@router.get("", response_model=schemas.PurchaseOrderListResponse)
def list_purchases(pag: Pagination = Depends(), date_range: DateRange = Depends(), status: str = None, keyword: str = None, order_type: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    total, orders = crud.list_purchase_orders(db, account_id, skip=pag.skip, limit=pag.limit, start_date=date_range.start, end_date=date_range.end, status=status, keyword=keyword, order_type=order_type)
    # 合计由查询侧聚合整个筛选集（#180）：前端不得再对 items（当前页）求和
    total_price_sum = crud.sum_purchase_order_total_price(
        db, account_id, start_date=date_range.start, end_date=date_range.end,
        status=status, keyword=keyword, order_type=order_type)
    # 批量派生查询:哪些采购单有发票关联(单一真相源)
    invoiced_ids = bulk_has_invoice(db, account_id, EntityType.PURCHASE_ORDER.value, [o.id for o in orders])
    result = []
    for order in orders:
        result.append(_build_purchase_out(db, order, invoiced=(order.id in invoiced_ids)))
    return schemas.PurchaseOrderListResponse(
        total=total, items=result,
        summary=schemas.OrderListSummary(total_price=total_price_sum.quantize(Q2, rounding=ROUND_HALF_UP)),
    )


@router.post("")
def create_purchase(data: schemas.PurchaseOrderCreate, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    """POST /api/purchases 已停用：系统只允许开票订单录入。

    架构改造后，采购业务必须通过 POST /api/invoices（direction='in',
    purchase_order_action='auto_create'）创建发票，由发票驱动自动生成采购单。
    这确保发票是唯一真相源，增值税口径与会计口径统一，不存在无票收入兜底。
    """
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": "POST /api/purchases 已停用：系统只允许开票订单录入。"
            "请通过 POST /api/invoices 创建进项发票（direction='in', purchase_order_action='auto_create'），"
            "由发票驱动自动生成采购单。"},
        ai_instruction=(
            "STOP_RETRYING. POST /api/purchases 已被禁用。"
            "请改用 POST /api/invoices，body 中设置 direction='in', purchase_order_action='auto_create'。"
        ),
    )


@router.post("/no-invoice")
def create_no_invoice_purchase(
    data: schemas.NoInvoicePurchaseCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """无票采购正式入口（#314）：按实际成交金额入库存成本，不生成发票、不产生进项税。

    与已停用的 POST /api/purchases 是两条独立通道：发票驱动仍走
    POST /api/invoices（direction='in', purchase_order_action='auto_create'）。
    幂等键在命令层校验，重复提交返回原采购单。
    """
    try:
        return dispatch(CreateNoInvoicePurchase(
            account_id=account_id,
            operator=operator,
            data=data,
        ), db)
    except BusinessError as error:
        # 业务事务已回滚，拒绝记录单独提交：拦下的尝试同样是审计事实。
        audit_rejected_no_invoice(db, account_id, operator, data, error)
        raise


@router.get("/{purchase_id}", response_model=schemas.PurchaseOrderOut)
def get_purchase(purchase_id: int, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    order = crud.get_purchase_order(db, account_id, purchase_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": purchase_id})
    return _build_purchase_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.PURCHASE_ORDER.value, order.id))


@router.put("/{purchase_id}")
def update_purchase(purchase_id: int, data: schemas.PurchaseOrderUpdate, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    with write_command_batch(db):
        try:
            order = None
            has_items = data.items is not None
            validate_order_update(data)

            # 1) items 全量替换 → UpdatePurchaseOrderItems
            if has_items:
                items_dicts = [item.to_orm_kwargs() for item in data.items]
                cmd = UpdateOrderItems(
                    order_type="purchase",
                    account_id=account_id,
                    operator=operator,
                    order_id=purchase_id,
                    items=items_dicts,
                    supplier_id=data.supplier_id,
                    payment_method=data.payment_method,
                    notes=data.notes,
                    status=data.status,
                    cash_handling=data.cash_handling or OrderCancelCashHandling.REJECT,
                )
                order = dispatch(cmd, db)
                if order is None:
                    # items=[] 语义为整单作废：单据保留为 cancelled，不硬删除
                    order = crud.get_purchase_order(db, account_id, purchase_id)
                    if order is None:
                        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": purchase_id})

            # 2) 无 items 时的状态切换 → Cancel
            if not has_items and data.status is not None:
                current = crud.get_purchase_order(db, account_id, purchase_id)
                if not current:
                    raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": purchase_id})
                if data.status == OrderStatus.CANCELLED and current.status != OrderStatus.CANCELLED:
                    dispatch(CancelOrder(
                        order_type="purchase", account_id=account_id, operator=operator, order_id=purchase_id,
                        cash_handling=data.cash_handling or OrderCancelCashHandling.REJECT,
                    ), db)

            # 3) 普通字段 → UpdatePurchaseOrderFields
            field_kwargs = {}
            for k in ('supplier_id', 'payment_method', 'payment_status', 'notes', 'image_url',
                      'inventory_account_code'):
                v = getattr(data, k, None)
                if v is not None:
                    field_kwargs[k] = v
            if has_items and data.status is not None:
                field_kwargs['status'] = data.status
            if not has_items and data.status is not None and data.status != OrderStatus.CANCELLED:
                field_kwargs['status'] = data.status
            if field_kwargs:
                dispatch(UpdateOrderFields(
                    order_type="purchase",
                    account_id=account_id,
                    operator=operator,
                    order_id=purchase_id,
                    cash_handling=data.cash_handling or OrderCancelCashHandling.REJECT,
                    **field_kwargs
                ), db)

            # 获取最新 order 对象
            if order is None:
                order = crud.get_purchase_order(db, account_id, purchase_id)
        except ValueError:
            # 异常原文不进响应（Error-AP1），与销售单更新分支同形状
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "更新采购单失败，请检查输入数据"})

    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": purchase_id})
    db.refresh(order)
    
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.PURCHASE_ORDER,
        entity_id=order.id,
        summary=f"采购单 {order.order_no} 更新成功",
        ai_hint="采购单已更新。",
        data=_build_purchase_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)).model_dump(),
    changes={}, success=True)
    return result.to_dict()


@router.post("/{purchase_id}/cancel")
def cancel_purchase(
    purchase_id: int,
    cash_handling: str | None = None,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """取消采购单（BR-19：保留审计轨迹+冲红凭证+回退库存，不物理删除）

    取代 DELETE /api/purchases/{id}，避免直接删除已完成订单导致总账/库存不一致。
    内部调用 CancelPurchaseOrder 命令。
    cash_handling：默认 reject（有有效付款时拒绝）；用户明确确认已实际退款时传 refund。
    """
    handling = cash_handling or OrderCancelCashHandling.REJECT
    try:
        order = dispatch(CancelOrder(
            order_type="purchase",
            account_id=account_id,
            operator=operator,
            order_id=purchase_id,
            cash_handling=handling,
        ), db)
    except ValueError as e:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "取消采购单失败，请检查状态"})

    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": purchase_id})
    db.refresh(order)

    refund_note = "；关联付款已按已实际退款逐笔冲销" if handling == OrderCancelCashHandling.REFUND else ""
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.PURCHASE_ORDER,
        entity_id=order.id,
        summary=f"采购单 {order.order_no} 已取消（冲红凭证+回退库存{refund_note}）",
        ai_hint="采购单已取消，关联凭证和库存已冲红/回退，记录保留以备审计。",
        data=_build_purchase_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)).model_dump(),
        changes={}, success=True,
    )
    return result.to_dict()


@router.post("/{purchase_id}/confirm-suspension")
def confirm_suspended_purchase(
    purchase_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """到期确认未来日期挂起的采购单（#83）

    只有业务日期已到的挂起单据能确认；确认后转已完成并补记入库与凭证。
    重复确认会因状态不是 suspended 被拒绝，不会二次入账。
    """
    order = dispatch(ConfirmSuspendedOrder(
        order_type="purchase",
        account_id=account_id,
        operator=operator,
        order_id=purchase_id,
        expected_state=OrderStatus.SUSPENDED,
    ), db)

    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": purchase_id})
    db.refresh(order)

    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.PURCHASE_ORDER,
        entity_id=order.id,
        summary=f"采购单 {order.order_no} 挂起到期确认完成",
        ai_hint="挂起单据已按原业务日期入账；入库与采购凭证已补记。",
        data=_build_purchase_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)).model_dump(),
    changes={}, success=True)
    return result.to_dict()


@router.post("/{purchase_id}/return")
def return_purchase(
    purchase_id: int,
    data: schemas.PurchaseReturnCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """采购退货（部分冲红，保留原单状态）

    支持多次部分退货：每次退货生成独立的冲红凭证 + 反向 StockMove。

    - 库存：InventoryEngine.reverse 退回指定数量（自动取原采购 unit_cost）
    - 凭证：按退货比例计算应付/库存/进项税额转出（move_type=purchase_return）
    - 付款：不自动冲销（如需退款，调用 /api/payments/{id}/reverse）
    """
    items = [{"product_id": it.product_id, "quantity": it.quantity} for it in data.items]
    order = dispatch(ReturnOrder(
        order_type="purchase",
        account_id=account_id,
        operator=operator,
        order_id=purchase_id,
        return_date=data.return_date, idempotency_key=data.idempotency_key or "",
        reason=data.reason,
        items=items,
    ), db)

    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": purchase_id})
    db.refresh(order)

    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.PURCHASE_ORDER,
        entity_id=order.id,
        summary=f"采购单 {order.order_no} 部分退货 {len(items)} 项",
        ai_hint="采购退货已记账，原单状态保留。库存退回 + 应付冲减 + 进项税额转出已生成。",
        data=_build_purchase_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)).model_dump(),
    changes={}, success=True)
    payload = result.to_dict()
    payload["data"]["return_receipt"] = order.return_receipt
    payload["data"]["idempotent_replay"] = bool(order.idempotent_replay)
    return payload


@router.delete("/{purchase_id}")
def delete_purchase(purchase_id: int, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    """只删除没有任何业务记录的草稿。其他单据保留历史。"""
    order = crud.get_purchase_order(db, account_id, purchase_id)
    if order is None or order.status != OrderStatus.PENDING:
        raise BusinessError(
            code=ErrorCode.READONLY_DATA,
            data={"details": "只允许直接删除未入账草稿。已生效采购单请通过取消操作删除并保留原单。"},
            ai_instruction="STOP_RETRYING. 不能物理删除此单，已生效单据请走取消入口。",
        )
    dispatch(DeleteOrder(order_type="purchase", account_id=account_id, operator=operator,
                         order_id=purchase_id), db)
    return OperationResult(
        operation=OperationType.DELETE, entity_type=EntityType.PURCHASE_ORDER, entity_id=purchase_id,
        summary="采购草稿已删除", ai_hint="未发生业务的采购草稿已删除。", data={}, changes={}, success=True,
    ).to_dict()

from fastapi import APIRouter, Depends, Query
from commands.confirmation import ConfirmationRequired
from commands.orders._no_invoice_receipt import (
    CreateNoInvoiceSaleWithReceipt, preview_no_invoice_sale_with_receipt,
)
from schemas.no_invoice_receipt import NoInvoiceSaleWithReceiptCreate
from fastapi.responses import JSONResponse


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
    CancelOrder, RestoreOrder,
    UpdateOrderItems, sale_edit_options,
    UpdateOrderFields, ReturnOrder, validate_order_update,
    ConfirmSuspendedOrder,
    CreateNoInvoiceSale, audit_rejected_no_invoice_sale,
)
from crud.invoice_linkage import has_invoice as linkage_has_invoice, bulk_has_invoice
from enums import OrderCancelCashHandling, OrderStatus, OrderType
from operation_result import OperationResult, EntityType, OperationType
from services.receivable_status import snapshot_for_order

import models
from routers.no_invoice_attempts import build_no_invoice_attempt_router

router = APIRouter()
router.include_router(build_no_invoice_attempt_router(
    entry="sale", command=CreateNoInvoiceSale, schema=schemas.NoInvoiceSaleCreate,
    order_model=models.SaleOrder, audit_rejection=audit_rejected_no_invoice_sale,
))


def _sale_master_name(db, order, model, identity, label):
    """A historical non-null master link must identify an actual same-book row."""
    try:
        return get_or_404(db, model, identity, order.account_id).name
    except BusinessError as error:
        if error.code not in (ErrorCode.PRODUCT_NOT_FOUND, ErrorCode.CUSTOMER_NOT_FOUND):
            raise
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
            "details": f"销售单 #{order.id} 原{label}主档归属无法在本账核实，请核对历史关联",
        }) from None


def _build_sale_out(db, order, invoiced: bool = False, remaining_receivable=None):
    items = []
    for item in order.items:
        items.append(schemas.SaleItemOut(
            id=item.id,
            product_id=item.product_id,
            product_name=_sale_master_name(db, order, models.Product, item.product_id, "商品"),
            quantity=item.quantity_l1,
            unit_price=item.unit_price_l1,
            gross_unit_price=item.gross_unit_price_l1,
            tax_rate=item.tax_rate_l1,
            total_price=item.total_price_l1,
            notes=item.notes or "",
        ))
    return schemas.SaleOrderOut(
        id=order.id,
        can_edit=can_edit_order(db, order),
        order_no=order.order_no,
        customer_id=order.customer_id,
        customer_name=("散客" if order.customer_id is None else
                       _sale_master_name(db, order, models.Customer, order.customer_id, "客户")),
        remaining_receivable=remaining_receivable,
        order_type=order.order_type if order.order_type is not None else OrderType.RETAIL,
        total_price=order.total_price_l1,
        has_invoice=invoiced,
        source_type=order.source_type,
        evidence=order.evidence,
        payment_status=order.payment_status,
        status=order.status,
        notes=order.notes,
        image_url=order.image_url or "",
        business_date=order.sale_date_l1,
        created_at=order.created_at,
        items=items
    )


@router.get("", response_model=schemas.SaleOrderListResponse)
def list_sales(pag: Pagination = Depends(), date_range: DateRange = Depends(), status: str = None,
               order_type: str = None, customer_name: str = None, payment_status: str = None,
               customer_id: int | None = Query(None, gt=0), include_receivable: bool = False,
               account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    filters = dict(start_date=date_range.start, end_date=date_range.end, status=status,
                   order_type=order_type, customer_name=customer_name,
                   payment_status=payment_status, customer_id=customer_id)
    total, orders = crud.list_sale_orders(db, account_id, skip=pag.skip, limit=pag.limit, **filters)
    # 合计由查询侧聚合整个筛选集（#180）：前端不得再对 items（当前页）求和
    total_price_sum = crud.sum_sale_order_total_price(
        db, account_id, **filters)
    # 批量派生查询:哪些销售单有发票关联(单一真相源)
    invoiced_ids = bulk_has_invoice(db, account_id, EntityType.SALE_ORDER.value, [o.id for o in orders])
    result = []
    for order in orders:
        remaining = None
        if include_receivable and order.status == OrderStatus.COMPLETED:
            snap = snapshot_for_order(db, account_id, order)
            if not snap["needs_review"]:
                remaining = snap["remaining"]
        result.append(_build_sale_out(db, order, invoiced=(order.id in invoiced_ids),
                                     remaining_receivable=remaining))
    return schemas.SaleOrderListResponse(
        total=total, items=result,
        summary=schemas.OrderListSummary(total_price=total_price_sum.quantize(Q2, rounding=ROUND_HALF_UP)),
    )


@router.post("")
def create_sale(data: schemas.SaleOrderCreate, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    """POST /api/sales 已停用：销售只有两条正式通道，通用建单接口不开放。

    - 有票销售：POST /api/invoices（direction='out', sale_order_action='auto_create'），
      由发票驱动自动生成销售单；
    - 无票销售：POST /api/sales/no-invoice，按实际成交含税金额确认收入，不生成发票。
    """
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": "POST /api/sales 已停用：有票销售走发票驱动，无票销售走专门入口。"
            "有票请通过 POST /api/invoices 创建销项发票（direction='out', sale_order_action='auto_create'）；"
            "无票请调用 POST /api/sales/no-invoice。"},
        ai_instruction=(
            "STOP_RETRYING. POST /api/sales 已被禁用。"
            "有票销售改用 POST /api/invoices（direction='out', sale_order_action='auto_create'）；"
            "无票销售改用 POST /api/sales/no-invoice。"
        ),
    )


@router.post("/no-invoice")
def create_no_invoice_sale(
    data: schemas.NoInvoiceSaleCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """无票销售正式入口：按实际成交含税金额确认收入，不生成发票、不伪造票号。

    与已停用的 POST /api/sales 是两条独立通道：发票驱动销售仍走
    POST /api/invoices（direction='out', sale_order_action='auto_create'）。
    幂等键在命令层校验，重复提交返回原销售单。初建只登记应收；
    已实际收款须用关联收款接口指定真实账户，不能直接传已收/部分收状态。
    """
    try:
        return dispatch(CreateNoInvoiceSale(
            account_id=account_id,
            operator=operator,
            data=data,
        ), db)
    except BusinessError as error:
        # 业务事务已回滚，拒绝记录单独提交：拦下的尝试同样是审计事实。
        audit_rejected_no_invoice_sale(db, account_id, operator, data, error)
        raise


@router.post("/no-invoice/with-company-receipt")
def create_no_invoice_sale_with_receipt(
    data: NoInvoiceSaleWithReceiptCreate,
    dry_run: bool = False,
    confirm_token: str | None = None,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """销售及一笔公司全额收款：预演不写入，正式入账须用已批准令牌。"""
    cmd = CreateNoInvoiceSaleWithReceipt(
        data=data, account_id=account_id, operator=operator, confirm_token=confirm_token,
    )
    if dry_run:
        return preview_no_invoice_sale_with_receipt(cmd, db)
    if not confirm_token:
        # 先完成真实预演，不把错误金额或不合法方案排进用户的批准列表。
        preview_no_invoice_sale_with_receipt(cmd, db)
    try:
        return dispatch(cmd, db)
    except ConfirmationRequired as pending:
        return JSONResponse(status_code=202, content={
            "status": "pending_confirmation", "confirm_token": pending.token,
            "summary": pending.summary, "expires_at": pending.expires_at,
        })


@router.get("/{sale_id}", response_model=schemas.SaleOrderOut)
def get_sale(sale_id: int, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    order = crud.get_sale_order(db, account_id, sale_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": sale_id})
    return _build_sale_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.SALE_ORDER.value, order.id))


@router.get("/{sale_id}/edit", response_model=schemas.SaleOrderEditOut)
def get_sale_for_edit(sale_id: int, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    order = crud.get_sale_order(db, account_id, sale_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": sale_id})
    invoiced = linkage_has_invoice(db, account_id, EntityType.SALE_ORDER.value, order.id)
    return {**_build_sale_out(db, order, invoiced=invoiced).model_dump(), **sale_edit_options(db, order)}


@router.put("/{sale_id}")
def update_sale(sale_id: int, data: schemas.SaleOrderUpdate, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    with write_command_batch(db):
        try:
            order = None
            has_items = data.items is not None
            validate_order_update(data)

            if not has_items and data.total_price is not None:
                raise BusinessError(code=ErrorCode.SALE_TOTAL_LOCK_UNSUPPORTED)

            # 非空明细全量替换，空列表只执行整单作废。
            if has_items:
                items_dicts = [item.to_orm_kwargs() for item in data.items]
                cmd = UpdateOrderItems(
                    order_type="sale",
                    account_id=account_id,
                    operator=operator,
                    order_id=sale_id,
                    items=items_dicts,
                    status=data.status,
                    total_price=data.total_price,
                    cash_handling=data.cash_handling or OrderCancelCashHandling.REJECT,
                )
                order = dispatch(cmd, db)
                if order is None:
                    # items=[] 语义为整单作废：单据保留为 cancelled，不硬删除
                    order = crud.get_sale_order(db, account_id, sale_id)
                    if order is None:
                        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": sale_id})

            # 2) 无 items 时的状态切换 → Cancel / Restore
            if not has_items and data.status is not None:
                current = crud.get_sale_order(db, account_id, sale_id)
                if not current:
                    raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": sale_id})
                if data.status == OrderStatus.CANCELLED and current.status != OrderStatus.CANCELLED:
                    dispatch(CancelOrder(
                        order_type="sale", account_id=account_id, operator=operator, order_id=sale_id,
                        cash_handling=data.cash_handling or OrderCancelCashHandling.REJECT,
                    ), db)
                elif data.status == OrderStatus.COMPLETED and current.status == OrderStatus.CANCELLED:
                    dispatch(RestoreOrder(order_type="sale", account_id=account_id, operator=operator, order_id=sale_id), db)

            # 变更草稿状态也必须经过命令层。
            field_kwargs = {}
            for k in ('customer_id', 'payment_status', 'notes', 'image_url'):
                v = getattr(data, k, None)
                if v is not None:
                    field_kwargs[k] = v
            if not has_items and data.status is not None and data.status != OrderStatus.CANCELLED:
                field_kwargs["status"] = data.status
            if field_kwargs:
                dispatch(UpdateOrderFields(
                    order_type="sale",
                    account_id=account_id,
                    operator=operator,
                    order_id=sale_id,
                    **field_kwargs
                ), db)

            # 获取最新 order 对象
            if order is None:
                order = crud.get_sale_order(db, account_id, sale_id)
        except ValueError as e:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "更新销售单失败，请检查输入数据"})

    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": sale_id})
    db.refresh(order)
    
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.SALE_ORDER,
        entity_id=order.id,
        summary=f"销售单 {order.order_no} 更新成功",
        ai_hint="销售单已更新。",
        data=_build_sale_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.SALE_ORDER.value, order.id)).model_dump(),
    changes={}, success=True)
    return result.to_dict()


@router.post("/{sale_id}/cancel")
def cancel_sale(
    sale_id: int,
    cash_handling: str | None = None,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """取消销售单（BR-19：保留审计轨迹+冲红凭证+回退库存，不物理删除）

    取代 DELETE /api/sales/{id}，避免直接删除已完成订单导致总账/库存不一致。
    内部调用 CancelSaleOrder 命令，与 PUT /{id} (status=cancelled) 走同一逻辑。
    cash_handling：默认 reject（有有效收款时拒绝）；用户明确确认已实际退款时传 refund。
    """
    handling = cash_handling or OrderCancelCashHandling.REJECT
    try:
        order = dispatch(CancelOrder(
            order_type="sale",
            account_id=account_id,
            operator=operator,
            order_id=sale_id,
            cash_handling=handling,
        ), db)
    except ValueError as e:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "取消销售单失败，请检查状态"})

    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": sale_id})
    db.refresh(order)

    refund_note = "；关联收款已按已实际退款逐笔冲销" if handling == OrderCancelCashHandling.REFUND else ""
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.SALE_ORDER,
        entity_id=order.id,
        summary=f"销售单 {order.order_no} 已取消（冲红凭证+回退库存{refund_note}）",
        ai_hint="销售单已取消，关联凭证和库存已冲红/回退，记录保留以备审计。",
        data=_build_sale_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.SALE_ORDER.value, order.id)).model_dump(),
        changes={}, success=True,
    )
    return result.to_dict()


@router.post("/{sale_id}/confirm-suspension")
def confirm_suspended_sale(
    sale_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """到期确认未来日期挂起的销售单（#83）

    只有业务日期已到的挂起单据能确认；确认后转已完成并补记库存与凭证。
    重复确认会因状态不是 suspended 被拒绝，不会二次入账。
    """
    order = dispatch(ConfirmSuspendedOrder(
        order_type="sale",
        account_id=account_id,
        operator=operator,
        order_id=sale_id,
        expected_state=OrderStatus.SUSPENDED,
    ), db)

    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": sale_id})
    db.refresh(order)

    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.SALE_ORDER,
        entity_id=order.id,
        summary=f"销售单 {order.order_no} 挂起到期确认完成",
        ai_hint="挂起单据已按原业务日期入账；库存与销售凭证已补记。",
        data=_build_sale_out(db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.SALE_ORDER.value, order.id)).model_dump(),
    changes={}, success=True)
    return result.to_dict()


@router.post("/{sale_id}/return")
def return_sale(
    sale_id: int,
    data: schemas.SaleReturnCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """销售退货（部分冲红，保留原单状态）

    支持多次部分退货：每次退货生成独立的 SaleReturn 单据，
    分摊记录与退货凭证的来源标识都指向该退货单 id。

    - 库存：InventoryEngine.reverse 回补指定数量（自动取原销售 unit_cost）
    - 凭证：按退货比例计算收入/税额/成本冲红（move_type=sale_return）
    - 收款：不自动冲销（如需退款，调用 /api/receipts/{id}/reverse）
    """
    items = [{"product_id": it.product_id, "quantity": it.quantity} for it in data.items]
    order = dispatch(ReturnOrder(
        order_type="sale",
        account_id=account_id,
        operator=operator,
        order_id=sale_id,
        return_date=data.return_date, idempotency_key=data.idempotency_key or "",
        reason=data.reason,
        items=items,
        red_invoice_id=data.red_invoice_id,
    ), db)

    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": sale_id})
    db.refresh(order)

    tax_info = getattr(order, "return_tax_info", {})
    data = _build_sale_out(
        db, order, invoiced=linkage_has_invoice(db, account_id, EntityType.SALE_ORDER.value, order.id)
    ).model_dump()
    data["return_tax_info"] = tax_info
    pending_hint = (
        "；红票待取得：本次税额为预计数，不能当作已开红票"
        if tax_info.get("red_invoice_pending") else ""
    )
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.SALE_ORDER,
        entity_id=order.id,
        summary=f"销售单 {order.order_no} 部分退货 {len(items)} 项",
        ai_hint=(
            "销售退货已记账，原单状态保留。库存回补 + 收入/成本冲红已生成"
            f"{pending_hint}。"
        ),
        data=data,
    changes={}, success=True)
    payload = result.to_dict()
    payload["data"]["return_receipt"] = order.return_receipt
    payload["data"]["idempotent_replay"] = bool(order.idempotent_replay)
    return payload


@router.delete("/{sale_id}")
def delete_sale(sale_id: int, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    """只删除没有任何业务记录的草稿。其他单据保留历史。"""
    order = crud.get_sale_order(db, account_id, sale_id)
    if order is None or order.status != OrderStatus.PENDING:
        raise BusinessError(
            code=ErrorCode.READONLY_DATA,
            data={"details": "只允许直接删除未入账草稿。已生效销售单请通过取消操作删除并保留原单。"},
            ai_instruction="STOP_RETRYING. 不能物理删除此单，已生效单据请走取消入口。",
        )
    dispatch(DeleteOrder(order_type="sale", account_id=account_id, operator=operator,
                         order_id=sale_id), db)
    return OperationResult(
        operation=OperationType.DELETE, entity_type=EntityType.SALE_ORDER, entity_id=sale_id,
        summary="销售草稿已删除", ai_hint="未发生业务的销售草稿已删除。", data={}, changes={}, success=True,
    ).to_dict()

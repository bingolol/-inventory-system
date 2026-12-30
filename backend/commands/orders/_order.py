"""参数化订单命令 — 6 个命令覆盖销售/采购全部业务操作

order_type='sale' | 'purchase' 区分销售/采购类型。
类型专有逻辑委托给 _sale.py / _purchase.py。
"""

from utils.dataclass_compat import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, List, Optional

from commands.base import Command, CommandHandler, dispatch, register
from commands.contract import CommandContract, IdempotencyDecl, ValidationCheck
from commands.confirmation import ConfirmationDecl
from ._return_request import return_request_identity, read_return_replay, validate_return_request, record_return_request
from ._return_impact import RETURN_IMPACT
from ._invoice_order_impact import INVOICE_ORDER_IMPACT,validate_invoice_order
from ._lifecycle_impact import CANCEL_IMPACT, DRAFT_IMPACT, CONFIRM_IMPACT, validate_cancel, validate_draft, validate_confirm, _no_audit
from crud.orders import get_purchase_order, get_sale_order
from enums import OrderCancelCashHandling, OrderStatus, ORDER_STATUS_VALUES
from errors import BusinessError, ErrorCode, legal_values_text
from lineage import reads, writes

from ._lifecycle import OrderLifecycle
from . import _sale, _purchase
from models import Account, Product, PurchaseItem, PurchaseOrder, SaleItem, SaleOrder, TaxpayerTypeHistory


def validate_order_update(data):
    """删除请求只处理单据和相关资金，拒绝夹带原单字段更改。"""
    if (data.items == [] or data.status == OrderStatus.CANCELLED) and data.model_dump(
            exclude_none=True, exclude={"status", "items", "cash_handling"}):
        raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                            data={"status": "删除", "action": "同时修改单据"})


def _load_order(db, account_id, order_type, order_id):
    """按订单类型取单据；不存在时抛 ORDER_NOT_FOUND（比价 guard 共用）。"""
    if order_type == "sale":
        order, label = get_sale_order(db, account_id, order_id), "销售单"
    elif order_type == "purchase":
        order, label = get_purchase_order(db, account_id, order_id), "采购单"
    else:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"未知订单类型: {order_type}"})
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": label, "order_id": order_id})
    return order, label


def _order_business_date(cmd, db):
    """订单取消/恢复/到期确认的实际入账日期：取原单业务日期（冲销与入账都记回原月）。"""
    if cmd.order_type not in ("sale", "purchase"):
        return None
    if type(cmd).__name__=="CancelOrder" and cmd.reversal_date is not None:return cmd.reversal_date
    order, _ = _load_order(db, cmd.account_id, cmd.order_type, cmd.order_id)
    return order.sale_date_l1 if cmd.order_type == "sale" else order.purchase_date_l1


def _guard_manual_status_write(order, amount_status, db=None):
    """#83：挂起状态只能由系统按未来业务日期判定，恢复只能走到期确认命令。

    - 不能手工把单据标成 suspended；
    - 挂起单据不能通过普通字段更新/明细更新改成别的状态，避免绕过库存与凭证联动；
    - 采购单状态转换按状态表校验（#468）：已过账单据不能退回待处理。
    """
    if amount_status is None:
        return
    if amount_status == OrderStatus.SUSPENDED:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "挂起状态由系统按未来业务日期自动判定，不能手工设置",
                  "order_id": order.id},
        )
    if order.status == OrderStatus.SUSPENDED:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "挂起单据只能通过到期确认接口恢复为已完成；"
                             "普通更新不能改状态，避免跳过库存与凭证联动",
                  "order_id": order.id, "status": order.status},
            ai_instruction="STOP_RETRYING. 挂起单据到期后要在界面点确认才生效；助手工具没有这个入口，请用户到界面确认。",
        )
    if amount_status not in ORDER_STATUS_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"未知订单状态: {amount_status}，合法值：{legal_values_text(ORDER_STATUS_VALUES)}"},
        )
    if isinstance(order, PurchaseOrder):
        _purchase.ensure_purchase_status_transition(order, amount_status, db=db)


# ═══════════════════════════════════════════════════════════
# 1. CreateOrder — 创建订单
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class CreateOrder(Command):
    business_date_field = "business_date"
    period_closed_action = "新增订单"
    order_type: str  # "sale" | "purchase"
    # sale fields
    customer_id: Optional[int] = None
    deduct_inventory: bool
    payment_status: str
    has_invoice: bool  # 已废弃：架构改造后所有订单必须由发票驱动，此字段仅作向后兼容保留
    # purchase fields
    supplier_id: Optional[int] = None
    payment_method: str
    inventory_account_code: str = ""  # 采购必填：库存科目（1403/1405），缺值由 lifecycle 拒绝
    # common fields
    business_date: Optional[datetime] = None
    notes: str = ""
    image_url: str = ""
    total_price: Optional[Decimal] = None
    tax_amount: Optional[Decimal] = None
    items: List[dict]
    auto_generated_from: Optional[str] = None  # 仅票号显示，不是授权
    source_invoice_id: Optional[int] = None
    input_tax_deducted: Optional[bool] = None
    contract=CommandContract(impact=INVOICE_ORDER_IMPACT,validation=(ValidationCheck("实际同账原发票及真实父",validate_invoice_order),),audit=lambda cmd,db,result:())


@register(CreateOrder)
class CreateOrderHandler(CommandHandler):
    @reads(Product.track_inventory_l3)
    @reads(Account.taxpayer_type_l3)
    def handle(self, cmd: CreateOrder, db: Any) -> Any:
        # 架构门禁（project_memory「禁止直接使用 CreateOrder」）：
        # 销售/采购业务必须走 CreateInvoice(direction='out'/'in', sale_order_action='auto_create') 路径，
        # 由发票驱动自动生成订单，确保发票是唯一真相源、增值税口径与会计口径统一。
        # 仅允许发票驱动路径（auto_generated_from 非空）通过；直接 CreateOrder 抛错。
        if not cmd.auto_generated_from or not cmd.source_invoice_id:
            direction = 'out' if cmd.order_type == 'sale' else 'in'
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"禁止直接创建{cmd.order_type}订单：系统只允许开票订单录入。"
                    f"请通过发票录入（direction='{direction}'，"
                    f"sale_order_action='auto_create' / purchase_order_action='auto_create'）创建发票，由发票自动生成订单。"},
                ai_instruction=(
                    f"STOP_RETRYING. CreateOrder 直接调用已被禁用。"
                    f"请改用 CreateInvoice(direction='{direction}', "
                    f"{'sale_order_action' if cmd.order_type == 'sale' else 'purchase_order_action'}='auto_create')。"
                ),
            )
        if cmd.order_type == "sale":
            return OrderLifecycle.create_sale_order(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                items=cmd.items, sale_date=cmd.business_date,
                customer_id=cmd.customer_id, total_price=cmd.total_price,
                tax_amount=cmd.tax_amount, has_invoice=cmd.has_invoice,
                notes=cmd.notes, image_url=cmd.image_url,
                payment_status=cmd.payment_status,
                deduct_inventory=cmd.deduct_inventory,
                auto_generated_from=cmd.auto_generated_from,source_invoice_id=cmd.source_invoice_id,
            )
        elif cmd.order_type == "purchase":
            return OrderLifecycle.create_purchase_order(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                items=cmd.items, purchase_date=cmd.business_date,
                supplier_id=cmd.supplier_id, total_price=cmd.total_price,
                tax_amount=cmd.tax_amount, payment_method=cmd.payment_method,
                inventory_account_code=cmd.inventory_account_code or None,
                notes=cmd.notes, image_url=cmd.image_url,
                auto_generated_from=cmd.auto_generated_from,source_invoice_id=cmd.source_invoice_id,
                input_tax_deducted=cmd.input_tax_deducted,
            )
        else:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"未知订单类型: {cmd.order_type}"})


# ═══════════════════════════════════════════════════════════
# 2. CancelOrder — 取消订单
# ═══════════════════════════════════════════════════════════

@dataclass
class CancelOrder(Command):
    business_date_field = _order_business_date
    period_closed_action = "取消订单"
    order_type: str
    order_id: int = 0
    # 关联有效收付款的处理口径（#476 / BR-6）：不传=默认拒绝；refund=已确认实际退款，取消同时逐笔冲销
    cash_handling: Optional[str] = None
    reversal_date: Optional[datetime] = None  # 仅真实红票反向父能指定红票实际记账日
    red_invoice_id: Optional[int] = None

    contract = CommandContract(
        validation=(ValidationCheck("真实原订单、退款确认及原影响期", validate_cancel),),
        audit=_no_audit, impact=CANCEL_IMPACT,
        confirmation=ConfirmationDecl(summary="{approval_summary}"),
    )

    @property
    def cash_handling_label(self) -> str:
        """待确认摘要里的口径提示：默认口径不改变原摘要文案。"""
        if self.cash_handling == OrderCancelCashHandling.REFUND:
            return "（已实际退款：同时逐笔冲销关联收付款）"
        return ""


@register(CancelOrder)
class CancelOrderHandler(CommandHandler):
    @reads(Product.track_inventory_l3)
    def handle(self, cmd: CancelOrder, db: Any) -> Any:
        if cmd.order_type == "sale":
            return OrderLifecycle.cancel_or_delete_sale_order(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id, delete=False, cash_handling=cmd.cash_handling,reversal_date=cmd.reversal_date,
            )
        elif cmd.order_type == "purchase":
            return OrderLifecycle.cancel_or_delete_purchase_order(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id, delete=False, cash_handling=cmd.cash_handling,reversal_date=cmd.reversal_date,
            )
        else:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"未知订单类型: {cmd.order_type}"})


# ═══════════════════════════════════════════════════════════
# 3. ReturnOrder — 订单退货（部分冲红，保留原单）
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class ReturnOrder(Command):
    order_type: str
    order_id: int = 0
    return_date: str = ""
    reason: str = ""
    items: List[dict]
    red_invoice_id: Optional[int] = None

    idempotency_key: str = ""
    contract = CommandContract(
        validation=(ValidationCheck("真实首次退货键、原单和实际日期", validate_return_request),),
        idempotency=IdempotencyDecl(key="idempotency_key", source="同账原退货单持久稳定请求键及原不可变摘要"),
        audit=record_return_request, impact=RETURN_IMPACT,
        confirmation=ConfirmationDecl(summary="{approval_summary}"),
    )

    def replay_if_already_applied(self, db):
        return read_return_replay(self,db)

    # 退货日期是字符串（YYYY-MM-DD），期间判据 _as_date 统一解析；
    # 空串解析失败闸门跳过，由退货流程自己的必填校验报 VALIDATION_ERROR
    business_date_field = "return_date"


@register(ReturnOrder)
class ReturnOrderHandler(CommandHandler):
    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    @reads(Product.track_inventory_l3)
    def handle(self, cmd: ReturnOrder, db: Any) -> Any:
        request_identity = return_request_identity(cmd)
        if cmd.order_type == "sale":
            return _sale.return_sale_order(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id, return_date=cmd.return_date,
                reason=cmd.reason, items=cmd.items,
                red_invoice_id=cmd.red_invoice_id, request_identity=request_identity,
            )
        elif cmd.order_type == "purchase":
            return _purchase.return_purchase_order(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id, return_date=cmd.return_date,
                reason=cmd.reason, items=cmd.items, request_identity=request_identity,
            )
        else:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"未知订单类型: {cmd.order_type}"})


# ═══════════════════════════════════════════════════════════
# 4. DeleteOrder — 删除订单
# ═══════════════════════════════════════════════════════════

@dataclass
class DeleteOrder(Command):
    contract = CommandContract(impact=DRAFT_IMPACT,audit=_no_audit,
        validation=(ValidationCheck("实际原草稿与可操作状态",validate_draft),))
    business_date_field = _order_business_date
    period_closed_action = "删除草稿"
    order_type: str
    order_id: int = 0


@register(DeleteOrder)
class DeleteOrderHandler(CommandHandler):
    def handle(self, cmd: DeleteOrder, db: Any) -> Any:
        if cmd.order_type == "sale":
            from domain.sale_order import SaleOrderDomain
            order = db.query(models.SaleOrder).filter(
                models.SaleOrder.id == cmd.order_id,
                models.SaleOrder.account_id == cmd.account_id,
            ).first()
            if not order:
                raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                    data={"order_type": "销售单", "order_id": cmd.order_id})
            domain = SaleOrderDomain.from_orm(order)
            if not domain.can_delete():
                raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                                    data={"status": order.status, "action": "删除"})
            return OrderLifecycle.cancel_or_delete_sale_order(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id, delete=True,
            )
        elif cmd.order_type == "purchase":
            order, _ = _load_order(db, cmd.account_id, cmd.order_type, cmd.order_id)
            if order.status == OrderStatus.SUSPENDED:
                # #83：挂起单据从未入账，删除会丢掉审计轨迹；只能取消或到期确认。
                raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                                    data={"status": order.status, "action": "删除"})
            return OrderLifecycle.cancel_or_delete_purchase_order(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id, delete=True,
            )
        else:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"未知订单类型: {cmd.order_type}"})


# ═══════════════════════════════════════════════════════════
# 5. UpdateOrderItems — 更新订单明细（全量替换）
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class UpdateOrderItems(Command):
    contract = CommandContract(impact=DRAFT_IMPACT,audit=_no_audit,
        validation=(ValidationCheck("实际原草稿与可操作状态",validate_draft),))
    business_date_field = _order_business_date
    period_closed_action = "修改订单明细"
    order_type: str
    order_id: int = 0
    items: List[dict]
    total_price: Optional[Decimal] = None
    # purchase-specific extra fields
    supplier_id: Optional[int] = None
    payment_method: Optional[str] = None
    notes: Optional[str] = None
    status: Optional[str] = None
    cash_handling: Optional[str] = None


@register(UpdateOrderItems)
class UpdateOrderItemsHandler(CommandHandler):
    @reads(Product.track_inventory_l3)
    @writes(SaleItem.quantity_l1)
    @writes(SaleItem.unit_price_l1)
    @writes(SaleItem.gross_unit_price_l1)
    @writes(SaleItem.tax_rate_l1)
    @writes(SaleItem.total_price_l1)
    @writes(SaleOrder.total_price_l1)
    @writes(SaleOrder.tax_amount_l1)
    @writes(PurchaseItem.quantity_l1)
    @writes(PurchaseItem.unit_price_l1)
    @writes(PurchaseItem.tax_rate_l1)
    @writes(PurchaseItem.total_price_l1)
    @writes(PurchaseOrder.total_price_l1)
    @writes(PurchaseOrder.tax_amount_l1)
    def handle(self, cmd: UpdateOrderItems, db: Any) -> Any:
        order, _ = _load_order(db, cmd.account_id, cmd.order_type, cmd.order_id)
        if not cmd.items and (cmd.status not in (None, OrderStatus.CANCELLED) or any(
                value is not None for value in (cmd.supplier_id, cmd.payment_method, cmd.notes, cmd.total_price))):
            raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                                data={"status": order.status, "action": "删除时同时修改单据"})
        if not cmd.items:
            dispatch(CancelOrder(account_id=cmd.account_id,operator=cmd.operator,order_type=cmd.order_type,
                                 order_id=cmd.order_id,cash_handling=cmd.cash_handling),db)
            return None
        if cmd.order_type != "sale" or cmd.status != order.status:
            _guard_manual_status_write(order, cmd.status, db=db)
        if cmd.order_type == "sale":
            return _sale.update_sale_items(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id, items=cmd.items, total_price=cmd.total_price,
                status=cmd.status, cash_handling=cmd.cash_handling,
            )
        elif cmd.order_type == "purchase":
            return _purchase.update_purchase_items(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id, items=cmd.items,
                supplier_id=cmd.supplier_id, payment_method=cmd.payment_method,
                notes=cmd.notes, status=cmd.status, cash_handling=cmd.cash_handling,
            )
        else:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"未知订单类型: {cmd.order_type}"})


# ═══════════════════════════════════════════════════════════
# 6. UpdateOrderFields — 更新订单普通字段
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateOrderFields(Command):
    contract = CommandContract(impact=DRAFT_IMPACT,audit=_no_audit,
        validation=(ValidationCheck("实际原草稿与可操作状态",validate_draft),))
    business_date_field = _order_business_date
    period_closed_action = "修改订单状态"
    order_type: str
    order_id: int = 0
    # sale fields
    customer_id: Optional[int] = None
    payment_status: Optional[str] = None
    # purchase fields
    supplier_id: Optional[int] = None
    payment_method: Optional[str] = None
    inventory_account_code: Optional[str] = None
    # common fields
    notes: Optional[str] = None
    image_url: Optional[str] = None
    status: Optional[str] = None
    cash_handling: Optional[str] = None


@register(UpdateOrderFields)
class UpdateOrderFieldsHandler(CommandHandler):
    @reads(Product.track_inventory_l3)
    @writes(PurchaseOrder.inventory_account_code_l3)
    def handle(self, cmd: UpdateOrderFields, db: Any) -> Any:
        order, _ = _load_order(db, cmd.account_id, cmd.order_type, cmd.order_id)
        _guard_manual_status_write(order, cmd.status, db=db)
        if cmd.status is not None and cmd.status != order.status:
            has_fields = any(value is not None for value in (
                cmd.customer_id, cmd.supplier_id, cmd.payment_method, cmd.payment_status,
                cmd.inventory_account_code, cmd.notes, cmd.image_url))
            if cmd.status == OrderStatus.CANCELLED and not has_fields:
                return dispatch(CancelOrder(
                    order_type=cmd.order_type, account_id=cmd.account_id, operator=cmd.operator,
                    order_id=cmd.order_id, cash_handling=cmd.cash_handling,
                ), db)
            if cmd.status == OrderStatus.COMPLETED and order.status == OrderStatus.PENDING:
                if has_fields:
                    from dataclasses import replace
                    dispatch(replace(cmd, status=None), db)
                return dispatch(ConfirmSuspendedOrder(account_id=cmd.account_id,operator=cmd.operator,
                    order_type=cmd.order_type,order_id=cmd.order_id,expected_state=OrderStatus.PENDING),db)
            raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                                data={"status": order.status, "action": "切换订单状态"})
        if cmd.order_type == "sale":
            return _sale.update_sale_fields(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id,
                customer_id=cmd.customer_id, payment_status=cmd.payment_status,
                notes=cmd.notes, image_url=cmd.image_url,
            )
        elif cmd.order_type == "purchase":
            return _purchase.update_purchase_fields(
                db=db, account_id=cmd.account_id, operator=cmd.operator,
                order_id=cmd.order_id,
                supplier_id=cmd.supplier_id, payment_method=cmd.payment_method,
                inventory_account_code=cmd.inventory_account_code,
                payment_status=cmd.payment_status,
                notes=cmd.notes, image_url=cmd.image_url,
            )
        else:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"未知订单类型: {cmd.order_type}"})


# ═══════════════════════════════════════════════════════════
# 7. RestoreOrder — 兼容旧调用，取消为终态
# ═══════════════════════════════════════════════════════════

@dataclass
class RestoreOrder(Command):
    contract = CommandContract(impact=DRAFT_IMPACT,audit=_no_audit,
        validation=(ValidationCheck("实际原草稿与可操作状态",validate_draft),))
    business_date_field = _order_business_date
    period_closed_action = "恢复订单"
    order_type: str
    order_id: int = 0


@register(RestoreOrder)
class RestoreOrderHandler(CommandHandler):
    def handle(self, cmd: RestoreOrder, db: Any) -> Any:
        order, _ = _load_order(db, cmd.account_id, cmd.order_type, cmd.order_id)
        raise BusinessError(code=ErrorCode.ORDER_NOT_EDITABLE, data={"order_no": order.order_no})


# ═══════════════════════════════════════════════════════════
# 8. ConfirmSuspendedOrder — 挂起单据到期确认（#83）
# ═══════════════════════════════════════════════════════════

@dataclass
class ConfirmSuspendedOrder(Command):
    contract = CommandContract(impact=CONFIRM_IMPACT,audit=_no_audit,
        validation=(ValidationCheck("原单状态、日期与真实发票来源",validate_confirm),))
    business_date_field = _order_business_date
    period_closed_action = "确认挂起订单"
    order_type: str
    order_id: int = 0
    expected_state: str = OrderStatus.SUSPENDED


@register(ConfirmSuspendedOrder)
class ConfirmSuspendedOrderHandler(CommandHandler):
    @reads(Product.track_inventory_l3)
    def handle(self, cmd: ConfirmSuspendedOrder, db: Any) -> Any:
        if cmd.expected_state == OrderStatus.PENDING:
            order,_=_load_order(db,cmd.account_id,cmd.order_type,cmd.order_id)
            return OrderLifecycle.confirm_draft(db,cmd.account_id,cmd.operator,order,cmd.order_type)
        return OrderLifecycle.confirm_suspended_order(
            db=db, account_id=cmd.account_id, operator=cmd.operator,
            order_id=cmd.order_id, order_type=cmd.order_type,
        )


# 运行时导入避免循环
import models  # noqa: E402

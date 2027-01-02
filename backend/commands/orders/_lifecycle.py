"""订单生命周期编排对象

集中销售单/采购单的创建、取消、删除等重复编排逻辑，
通过 OrderIntake seam 共享创建流程，类型专有行为由 adapter 注入。
"""

from typing import Any

import models
from crud.invoices import get_active_invoice_by_no
from crud.orders import can_edit_order as can_edit_order, draft_blockers, get_purchase_order, get_sale_order
from account_codes import INVENTORY_ACCOUNT_CODES
from enums import OrderCancelCashHandling, OrderStatus
from errors import BusinessError, ErrorCode, legal_values_text
from events import emit
from lineage import reads, writes

from ._cash_cancel import apply_order_cancel_cash
from services.order_intake import SALE_INTAKE, PURCHASE_INTAKE
from models import Account, Product, PurchaseItem, PurchaseOrder, SaleItem, SaleOrder



def require_order_draft(db, order):
    if draft_blockers(db, order):
        raise BusinessError(code=ErrorCode.ORDER_NOT_EDITABLE, data={"order_no": order.order_no})


def _assert_order_deletable(db, order):
    blockers = draft_blockers(db, order)
    if blockers:
        raise BusinessError(
            code=ErrorCode.ORDER_HAS_BUSINESS_RECORDS,
            data={"order_no": order.order_no, "details": "、".join(blockers)},
        )


class OrderLifecycle:
    """销售/采购订单生命周期编排

    所有方法均假设已处于有效的 db session/事务上下文中，
    调用方负责 commit/rollback 边界。
    """

    _sale_intake = SALE_INTAKE
    _purchase_intake = PURCHASE_INTAKE

    # ═══════════════════════════════════════════════════════════
    # 销售单创建
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    @reads(Product.track_inventory_l3)
    @writes(SaleOrder.total_price_l1)
    @writes(SaleOrder.tax_amount_l1)
    @writes(SaleOrder.has_invoice_l1)
    @writes(SaleOrder.sale_date_l1)
    @writes(SaleItem.quantity_l1)
    @writes(SaleItem.unit_price_l1)
    @writes(SaleItem.gross_unit_price_l1)
    @writes(SaleItem.tax_rate_l1)
    @writes(SaleItem.total_price_l1)
    @writes(SaleItem.unit_cost_l2)
    def create_sale_order(
        db: Any,
        account_id: int,
        operator: str,
        items,
        sale_date: Any,
        # 必填位置在默认参数之前（Python 语法要求）；不给业务默认值：
        # 上游填了 True，下游 _require_bool 的拒绝路径就永远打不中（#242）
        has_invoice: bool,
        customer_id: int = None,
        total_price: Any = None,
        tax_amount: Any = None,
        notes: str = "",
        image_url: str = "",
        order_no: str = None,
        auto_generated_from: str = None,
        source_invoice_id: int = None,
        deduct_inventory: bool = True,
        allow_no_invoice: bool = False,
        source_type: str = None,
        idempotency_key: str = None,
        evidence: str = None,
        *,
        payment_status: str,
    ) -> models.SaleOrder:
        """创建销售单并触发库存出库、销售凭证生成事件。

        allow_no_invoice 只给无票销售入口用：为 True 时 auto_generated_from 必须为空，
        intake seam 按显式无票来源放行，不伪造发票号。发票驱动路径的行为不变。
        """
        return OrderLifecycle._sale_intake.create_order(
            db=db, account_id=account_id, operator=operator,
            items=items, business_date=sale_date, partner_id=customer_id,
            total_price=total_price, tax_amount=tax_amount,
            has_invoice=has_invoice, notes=notes, image_url=image_url,
            payment_status=payment_status, order_no=order_no,
            auto_generated_from=auto_generated_from,source_invoice_id=source_invoice_id,
            deduct_inventory=deduct_inventory,
            allow_no_invoice=allow_no_invoice,
            source_type=source_type,
            idempotency_key=idempotency_key,
            evidence=evidence,
        )

    @staticmethod
    def replace_sale_lines(db, order, operator, lines, tax):
        """替换无关联草稿明细，不触碰库存或凭证。"""
        require_order_draft(db, order)
        account_id = order.account_id
        intake = OrderLifecycle._sale_intake
        intake.validate_lines(db, account_id, lines)
        # Explicitly enlist each actual old row before the flush observer.
        # Relationship delete-orphan alone schedules the physical DELETE too
        # late for its pre-flush identity/count proof.
        for old_item in tuple(order.items):
            db.delete(old_item)
        db.flush()
        db.expire(order, ["items"])
        intake.save_lines(db, account_id, order, lines, tax)
        # 通过外键写入的行要重新加载，库存与凭证必须使用本次保存的明细。
        db.expire(order, ["items"])
        emit("sale_order.items_updated", db=db, account_id=account_id, order=order,
             operator=operator, log_action="update",
             log_detail=f"更新销售单明细 {order.order_no}")
        db.flush()

    # ═══════════════════════════════════════════════════════════
    # 采购单创建
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    @reads(Product.track_inventory_l3)
    @reads(Account.taxpayer_type_l3)
    @writes(PurchaseOrder.total_price_l1)
    @writes(PurchaseOrder.tax_amount_l1)
    @writes(PurchaseOrder.purchase_date_l1)
    @writes(PurchaseOrder.input_tax_deducted_l1)
    @writes(PurchaseOrder.inventory_account_code_l3)
    @writes(PurchaseItem.quantity_l1)
    @writes(PurchaseItem.unit_price_l1)
    @writes(PurchaseItem.tax_rate_l1)
    @writes(PurchaseItem.total_price_l1)
    def create_purchase_order(
        db: Any,
        account_id: int,
        operator: str,
        items,
        purchase_date: Any,
        supplier_id: int = None,
        total_price: Any = None,
        tax_amount: Any = None,
        notes: str = "",
        image_url: str = "",
        order_no: str = None,
        auto_generated_from: str = None,
        source_invoice_id: int = None,
        inventory_account_code: str = None,
        input_tax_deducted: bool = None,
        allow_no_invoice: bool = False,
        source_type: str = None,
        evidence: str = None,
        idempotency_key: str = None,
        *,
        payment_method: str,
        payment_status: str,
    ) -> models.PurchaseOrder:
        """创建采购单并触发库存入库、采购凭证生成事件。

        allow_no_invoice 只给无票采购入口用（#314）：为 True 时 auto_generated_from 必须为空，
        intake seam 按显式无票来源放行，不会伪造发票号。
        """
        if inventory_account_code is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "PurchaseOrder.inventory_account_code_l3",
                      "field_label": "采购订单库存科目"},
            )
        if inventory_account_code not in INVENTORY_ACCOUNT_CODES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"采购存货科目“{inventory_account_code}”不合法，"
                                 f"合法值：{legal_values_text(INVENTORY_ACCOUNT_CODES)}"},
            )
        return OrderLifecycle._purchase_intake.create_order(
            db=db, account_id=account_id, operator=operator,
            items=items, business_date=purchase_date, partner_id=supplier_id,
            total_price=total_price, tax_amount=tax_amount,
            notes=notes, image_url=image_url,
            payment_method=payment_method, payment_status=payment_status,
            order_no=order_no,
            auto_generated_from=auto_generated_from,source_invoice_id=source_invoice_id,
            allow_no_invoice=allow_no_invoice,
            inventory_account_code=inventory_account_code, input_tax_deducted=input_tax_deducted,
            source_type=source_type, evidence=evidence, idempotency_key=idempotency_key,
        )

    # ═══════════════════════════════════════════════════════════
    # 销售单取消 / 删除
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    @reads(Product.track_inventory_l3)
    @writes(SaleItem.unit_cost_l2)
    def cancel_or_delete_sale_order(
        db: Any,
        account_id: int,
        operator: str,
        order_id: int,
        delete: bool = False,
        cash_handling: str = OrderCancelCashHandling.REJECT,
        reversal_date=None,
    ) -> Any:
        """取消或删除销售单；cash_handling 口径见 services.order_cancel_guard（#476 / BR-6）。"""
        order = get_sale_order(db, account_id, order_id)
        if not order:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "销售单", "order_id": order_id})

        if delete:
            _assert_order_deletable(db, order)
        elif order.status == OrderStatus.PENDING:
            require_order_draft(db, order)

        old_status = order.status

        if not delete:
            from domain.sale_order import SaleOrderDomain
            domain = SaleOrderDomain.from_orm(order)
            violations = domain.validate()
            if violations:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": f"销售单校验失败: {'; '.join(violations)}"})
            domain.transition_to(OrderStatus.CANCELLED)
            apply_order_cancel_cash(db, account_id, order, "sale", cash_handling, operator=operator)

        event_name = "sale_order.deleted" if delete else "sale_order.cancelled"
        log_action = "delete" if delete else "update"
        log_detail = (
            f"删除销售单 {order.order_no}: 状态={old_status}"
            if delete
            else f"取消销售单 {order.order_no}: 状态={old_status}->cancelled"
        )
        emit(event_name, db=db, account_id=account_id, order=order, operator=operator,
             old_status=old_status, log_action=log_action, log_detail=log_detail,reversal_date=reversal_date)

        if delete:
            db.delete(order)
        else:
            # 冲销记录必须先于删除标记落库，两者共用同一事务。
            db.flush()
            order.status = domain.status
        db.flush()
        return True if delete else order

    # ═══════════════════════════════════════════════════════════
    # 采购单取消 / 删除
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    @reads(Product.track_inventory_l3)
    def cancel_or_delete_purchase_order(
        db: Any,
        account_id: int,
        operator: str,
        order_id: int,
        delete: bool = False,
        cash_handling: str = OrderCancelCashHandling.REJECT,
        reversal_date=None,
    ) -> Any:
        """取消或删除采购单；cash_handling 口径见 services.order_cancel_guard（#476 / BR-6）。"""
        order = get_purchase_order(db, account_id, order_id)
        if not order:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "采购单", "order_id": order_id})

        if delete:
            _assert_order_deletable(db, order)
        elif order.status == OrderStatus.PENDING:
            require_order_draft(db, order)

        if not delete and order.status == OrderStatus.CANCELLED:
            raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                                data={"status": order.status, "action": "取消"})

        if not delete:
            apply_order_cancel_cash(db, account_id, order, "purchase", cash_handling, operator=operator)

        old_status = order.status

        event_name = "purchase_order.deleted" if delete else "purchase_order.cancelled"
        log_detail = (
            f"删除采购单 {order.order_no}: 状态={old_status}"
            if delete
            else f"取消采购单 {order.order_no}: 状态={old_status}->cancelled"
        )
        emit(event_name, db=db, account_id=account_id, order=order, operator=operator,
             old_status=old_status, log_action="delete" if delete else "update", log_detail=log_detail,reversal_date=reversal_date)

        if delete:
            db.delete(order)
        else:
            # 冲销记录必须先于删除标记落库，两者共用同一事务。
            db.flush()
            order.status = OrderStatus.CANCELLED
        db.flush()
        return True if delete else order

    # ═══════════════════════════════════════════════════════════
    # 挂起单据到期确认（#83）
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    @reads(Product.track_inventory_l3)
    def confirm_suspended_order(
        db: Any,
        account_id: int,
        operator: str,
        order_id: int,
        order_type: str = "sale",
    ) -> Any:
        """把到期的挂起单据转完成并入账（库存+凭证），按原业务日期过账。

        - 只有 suspended 可确认；重复确认因状态不符被拒绝（幂等）。
        - 业务日期未到拒绝确认，不改日期。
        - 源发票已冲红时拒绝确认，避免用失效发票入账。
        - 跨月/跨年确认按原业务日期过账；已申报期间的更正按更正申报处理（见文档）。
        """
        from policy.business_date import as_business_date, require_business_date_reached

        if order_type == "sale":
            order = get_sale_order(db, account_id, order_id)
            intake = OrderLifecycle._sale_intake
            date_field = "sale_date_l1"
            label = "销售单"
        elif order_type == "purchase":
            order = get_purchase_order(db, account_id, order_id)
            intake = OrderLifecycle._purchase_intake
            date_field = "purchase_date_l1"
            label = "采购单"
        else:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"未知订单类型: {order_type}"})
        if not order:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": label, "order_id": order_id})
        if order.status != OrderStatus.SUSPENDED:
            raise BusinessError(
                code=ErrorCode.ORDER_INVALID_STATE,
                data={"status": order.status, "action": "确认挂起单据"},
                ai_instruction="STOP_RETRYING. 只有挂起状态才能确认；已确认或已取消的单据不能重复确认。",
            )

        business_date = getattr(order, date_field)
        require_business_date_reached(business_date)
        day = as_business_date(business_date)

        invoice_no = order.auto_generated_from
        if invoice_no:
            invoice = get_active_invoice_by_no(db, account_id, invoice_no)
            if invoice is None:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": (
                        f"挂起{label} {order.order_no} 的源发票 {invoice_no} 已冲红或不存在，"
                        "不能确认入账；请先核对发票"
                    ), "order_id": order_id, "invoice_no": invoice_no},
                    ai_instruction="STOP_RETRYING. 源发票已失效，禁止确认挂起单据。",
                )

        return OrderLifecycle._post_order(db, account_id, operator, order, order_type, intake, day)

    @staticmethod
    def confirm_draft(db, account_id, operator, order, order_type):
        from policy.business_date import as_business_date, require_business_date_reached

        require_order_draft(db, order)
        intake = OrderLifecycle._sale_intake if order_type == "sale" else OrderLifecycle._purchase_intake
        business_date = getattr(order, intake.adapter.date_field)
        require_business_date_reached(business_date)
        if not order.items:
            raise BusinessError(code=ErrorCode.ORDER_EMPTY_ITEMS,
                                data={"order_type": intake.adapter.order_type_label})
        return OrderLifecycle._post_order(db, account_id, operator, order, order_type, intake,
                                         as_business_date(business_date))

    @staticmethod
    def _post_order(db, account_id, operator, order, order_type, intake, day):
        label = intake.adapter.order_type_label
        business_date = getattr(order, intake.adapter.date_field)
        old_status = order.status
        # The draft/suspension is still unposted here. Recheck the same original
        # classification before any status, inventory or journal mutation.
        intake.validate_saved_classification(db, account_id, order)
        if order_type == "sale":
            from domain.sale_order import SaleOrderDomain
            domain = SaleOrderDomain.from_orm(order)
            domain.transition_to(OrderStatus.COMPLETED)
            order.status = domain.status
        else:
            # 采购侧尚无领域状态机，状态落库仍在此处完成。
            order.status = OrderStatus.COMPLETED
        db.flush()

        adapter = intake.adapter
        adapter.emit_created_event(
            db=db, account_id=account_id, order=order, operator=operator,
            deduct_inventory=True, log_action="update",
            log_detail=(f"{label} {order.order_no} 确认入账: 业务日期={day.isoformat()}, "
                        f"状态={old_status}->completed"),
        )
        adapter.post_create_checks(db=db, account_id=account_id, order=order, date_value=business_date)
        db.flush()
        return order

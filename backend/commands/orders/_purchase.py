"""采购单领域规则/校验 — 被 _order.py 的参数化命令调用"""

from datetime import datetime
from decimal import Decimal

import models
from domain.line_tax import resolve_line_tax
from enums import ENUM_LABELS, OrderCancelCashHandling, OrderStatus, InvoiceDirection, OrderSourceKind
from events import emit
from commands.orders._invoice_lines import reject_duplicate_products
from ._lifecycle import OrderLifecycle
from crud.products import get_product
from crud.orders import get_purchase_order, get_first_purchase_stock_move
from crud.invoice_linkage import has_invoice
from models_finance import AccountMove
from services.accounting_periods import get_ledger
from accounting_engine import AccountingEngine
from utils import _d
from errors import BusinessError, ErrorCode, legal_values_text
from account_codes import INVENTORY_ACCOUNT_CODES
from utils import Q2
from utils.price import with_tax_from, ROUND_HALF_UP
from engine_inventory import InventoryEngine
from engine_finance import FinanceEngine
from lineage import writes
from services.payable_status import (
    recalculate_payment_status, snapshot as payable_snapshot,
)
from services.return_allocation import new_return_source, prepare_return
from utils.sequencer import next_order_no
from services.purchase_pool_guard import (
    ensure_purchase_cancel_pool_can_absorb,
    ensure_purchase_return_line_can_absorb,
)
from services.order_cancel_guard import apply_order_cancel_cash
from operation_result import EntityType

_accounting = AccountingEngine()

# 采购单允许的状态转换（#468，与销售单 domain/sale_order.py 同口径）：
# 已完成单已入账库存与应付，只能走向已取消；退回待处理会让已入账记录继续生效，
# 再次置完成又会重复入库、重复确认应付。
_PURCHASE_STATUS_TRANSITIONS = {
    OrderStatus.PENDING: frozenset({OrderStatus.COMPLETED, OrderStatus.CANCELLED}),
    OrderStatus.COMPLETED: frozenset({OrderStatus.CANCELLED}),
    OrderStatus.CANCELLED: frozenset({OrderStatus.COMPLETED}),
    OrderStatus.SUSPENDED: frozenset({OrderStatus.COMPLETED, OrderStatus.CANCELLED}),
}


def _has_active_purchase_journal(db, order) -> bool:
    """该采购单是否已有生效的正向凭证（最新一张不是冲红凭证）。"""
    from finance_integration import get_existing_ledger_id
    from models_finance import AccountMove
    ledger_id = get_existing_ledger_id(db, order.account_id)
    if ledger_id is None:
        return False
    latest = db.query(AccountMove.is_reversal).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.PURCHASE_ORDER.value,
        AccountMove.source_id == order.id,
    ).order_by(AccountMove.id.desc()).first()
    return latest is not None and not latest[0]


def ensure_purchase_status_transition(order, target_status, db=None) -> None:
    """校验采购单状态转换（#468）：非法转换在写库前拒绝，拒绝不留半笔记录。"""
    if target_status is None or target_status == order.status:
        return
    if target_status in _PURCHASE_STATUS_TRANSITIONS.get(order.status, frozenset()):
        if (db is not None and order.status == OrderStatus.PENDING
                and target_status == OrderStatus.COMPLETED
                and _has_active_purchase_journal(db, order)):
            raise BusinessError(
                code=ErrorCode.ORDER_INVALID_STATE,
                data={
                    "status": order.status,
                    "action": "重复完成入账",
                    "order_id": order.id,
                    "details": "采购单仍为待处理，但已有生效的采购凭证与入库记录（历史状态不一致）；"
                               "再次置完成会重复入库、重复确认应付，请先核对原单",
                },
                ai_instruction="STOP_RETRYING. 该采购单已有生效凭证与入库，不能再次完成入账；请核对原单后处理。",
            )
        return
    label = ENUM_LABELS["order_status"].get(target_status, target_status)
    action = "退回待处理" if target_status == OrderStatus.PENDING else f"改为{label}"
    raise BusinessError(
        code=ErrorCode.ORDER_INVALID_STATE,
        data={
            "status": order.status,
            "action": action,
            "order_id": order.id,
            "requested_status": target_status,
        },
        ai_instruction=(
            "STOP_RETRYING. 采购单状态转换不被允许：已完成的采购单不能退回待处理；"
            "如需更正，请先取消冲红后重新录入，或恢复已取消的采购单。"
        ),
    )


def return_purchase_order(db, account_id, operator, order_id, return_date, reason, items):
    """采购退货 — 提取自 ReturnPurchaseOrderHandler"""
    from finance_integration import get_or_create_ledger_id, post_journal

    order = get_purchase_order(db, account_id, order_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "采购单", "order_id": order_id})
    if order.status != OrderStatus.COMPLETED:
        raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                            data={"status": order.status, "action": "退货"})

    if not return_date:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "退货日期不能为空，请提供业务发生日期"},
                            ai_instruction="STOP_RETRYING. return_date 字段必填。")
    # 退货日期的已月结拦截由派发闸门按声明拦（ReturnOrder.business_date_field）
    if not items:
        raise BusinessError(code=ErrorCode.ORDER_EMPTY_ITEMS,
                            data={"order_type": "采购退货单"})

    reject_duplicate_products(items)
    original_qty_map = {item.product_id: item.quantity_l1 for item in order.items}
    for ret in items:
        pid = ret['product_id']
        if pid not in original_qty_map:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"商品 {pid} 不在原采购单中"})
        if ret['quantity'] > original_qty_map[pid]:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"退货数量 {ret['quantity']} 超过原采购数量 {original_qty_map[pid]}"},
                ai_instruction=f"STOP_RETRYING. 商品 ID={pid} 原采购 {original_qty_map[pid]} 件，退货不能超过此数量。"
            )

    # 先找原始发票（真相源）
    original_invoice = db.query(models.Invoice).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_order_type == EntityType.PURCHASE_ORDER.value,
        models.Invoice.related_order_id == order.id,
        models.Invoice.direction == InvoiceDirection.IN,
        models.Invoice.is_reversed == False,
    ).first()

    # 与采购入账同一口径：普票/小规模/未确认抵扣时不转出进项税
    enable_vat_deduction = FinanceEngine(db, account_id).input_vat_deductible(order)

    # 退货按原采购行金额冲回；缺少逐行税额的旧订单仍拒绝。
    FinanceEngine.require_known_line_tax_allocation(order)

    eng = InventoryEngine(db)
    allocations = []
    return_dt = (datetime.fromisoformat(return_date)
                 if isinstance(return_date, str) else return_date)
    if not isinstance(return_dt, datetime):
        return_dt = datetime.combine(return_dt, datetime.min.time())

    if enable_vat_deduction and not original_invoice:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"采购退货未找到原始进项发票，无法计算税额。请先为采购单 {order.order_no} 录入进项发票后再退货，或联系管理员处理。"},
            ai_instruction="STOP_RETRYING. 必须创建进项发票后才能退货（一般纳税人需发票税额做进项转出）。"
        )

    total_inventory_cost = Decimal("0")
    total_tax_ret = Decimal("0")
    total_gross_ret = Decimal("0")
    # 退货池吸收守卫的跨行累计缓存（与整单取消守卫同口径，R2b/B-2）：
    # 只在冲回 > 剩余价值时拦，未售出、池充足的部分退货照常通过
    available_pool = {}
    for ret in items:
        pid = ret['product_id']
        qty_ret = Decimal(str(ret['quantity']))
        if qty_ret <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "退货数量必须大于 0", "product_id": pid},
            )
        orig_item = next(it for it in order.items if it.product_id == pid)
        orig_qty = Decimal(str(orig_item.quantity_l1))
        if orig_qty <= 0:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "退货时商品数量为0或负数", "product_id": pid, "quantity": str(orig_qty)})

        original_move = get_first_purchase_stock_move(db, account_id, order.id, pid)
        original_cost = _accounting.purchase_original_line_cost(
            movement_cost=(original_move.total_cost_l2 if original_move else None),
            movement_present=original_move is not None,
            line_net=orig_item.total_price_l1,
            line_gross=orig_item.amount_with_tax_l1,
            header_gross=order.total_price_l1,
            line_count=len(order.items),
            enable_vat_deduction=enable_vat_deduction,
            product_id=pid,
        )

        if enable_vat_deduction:
            line_tax = resolve_line_tax(
                orig_item.tax_amount_l1,
                line_count=len(order.items),
                header_tax=order.tax_amount_l1,
            )
            original_tax = line_tax.copy_abs()
        else:
            original_tax = Decimal("0")

        allocation = prepare_return(
            db,
            account_id=account_id,
            order_type=EntityType.PURCHASE_ORDER.value,
            order_id=order.id,
            product_id=pid,
            return_type=EntityType.PURCHASE_RETURN.value,
            return_date=return_dt.date(),
            quantity=qty_ret,
            original_quantity=orig_qty,
            original_cost=original_cost,
            original_tax=original_tax,
            basis={"source": "return_purchase_order",
                   "original_move_id": original_move.id if original_move else None},
        )
        inventory_cost_ret = allocation.current_cost
        tax_ret = allocation.current_tax if enable_vat_deduction else Decimal("0")

        # 冲回前先过池吸收守卫：冲回金额超过剩余库存价值时拒绝（R2b/B-2）
        ensure_purchase_return_line_can_absorb(
            db, account_id, order, pid, inventory_cost_ret, available_pool)

        allocations.append(allocation)
        gross_ret = with_tax_from(inventory_cost_ret, tax_ret)
        total_inventory_cost += inventory_cost_ret
        total_tax_ret += tax_ret
        total_gross_ret += gross_ret

    inventory_cost_ret = total_inventory_cost.quantize(Q2, rounding=ROUND_HALF_UP)
    tax_amount_ret = total_tax_ret.quantize(Q2, rounding=ROUND_HALF_UP)
    total_with_tax_ret = total_gross_ret.quantize(Q2, rounding=ROUND_HALF_UP)

    doc = models.PurchaseReturn(
        ledger_id=get_or_create_ledger_id(db, account_id),
        return_no=next_order_no(db, account_id, "CT", return_dt),
        original_order_id=order.id, supplier_id=order.supplier_id,
        total_with_tax_l1=total_with_tax_ret, return_date_l1=return_dt, reason=reason,
    )
    ref = new_return_source(db, doc, EntityType.PURCHASE_RETURN)
    for allocation in allocations:
        allocation.return_id = doc.id
        db.add(allocation)
        product = get_product(db, account_id, allocation.product_id)
        if product and product.track_inventory_l3:
            eng.reverse(
                account_id=account_id, product_id=allocation.product_id,
                quantity=int(allocation.quantity), unit_cost=Decimal("0"),
                source_type=EntityType.PURCHASE_ORDER.value, source_id=order.id,
                operator=operator, source_id_override=doc.id, move_date=return_dt,
                total_cost_override=allocation.current_cost,
                cause_source_type=EntityType.PURCHASE_RETURN.value, cause_source_id=doc.id,
            )

    move = post_journal(db, account_id, EntityType.PURCHASE_RETURN.value, {
        "partner_id": order.supplier_id or 0,
        "total_with_tax": total_with_tax_ret,
        "inventory_cost_return": inventory_cost_ret,
        "tax_return": tax_amount_ret if enable_vat_deduction else Decimal("0"),
        "enable_vat_deduction": enable_vat_deduction,
        "source_model": ref.source_type,
        "source_id": ref.source_id,
        "date": return_date,
    })

    doc.move_id = move.id
    doc.status = move.state
    emit("purchase_order.returned", db=db, account_id=account_id, order=order,
         operator=operator, return_amount=total_with_tax_ret,
         log_action="return",
         log_detail=f"采购退货 {order.order_no}: 退货金额={total_with_tax_ret}, 原因={reason or '未提供'}")
    recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)
    db.flush()
    return order


def _supplier_locked(db, order):
    """已入账或存在关联业务的采购单锁定供应商。

    总账应付分录的往来对象取入账当时供应商，对账单按订单当前供应商归集；
    事后单边改供应商会让两套口径指向不同的人，因此与销售单换客户同口径锁定：
    已入账、有发票、有付款/垫付、有退货或已有凭证（含取消后的冲红凭证）都不可直接换。
    """
    kind = EntityType.PURCHASE_ORDER.value
    if order.status == OrderStatus.COMPLETED or has_invoice(db, order.account_id, kind, order.id):
        return True
    if db.query(models.Payment.id).filter_by(
            account_id=order.account_id, settled_entity_type=kind, settled_entity_id=order.id).first():
        return True
    if db.query(models.PersonalAdvance.id).filter_by(
            account_id=order.account_id, settled_entity_type=kind, settled_entity_id=order.id).first():
        return True
    ledger = get_ledger(db, order.account_id)
    if ledger is None:
        return False
    if db.query(models.PurchaseReturn.id).filter_by(
            ledger_id=ledger.id, original_order_id=order.id).first():
        return True
    return db.query(AccountMove.id).filter_by(
        ledger_id=ledger.id, source_type=kind, source_id=order.id).first() is not None


def _ensure_supplier_change_allowed(db, order, supplier_id):
    if supplier_id is not None and supplier_id != order.supplier_id and _supplier_locked(db, order):
        raise BusinessError(code=ErrorCode.PURCHASE_SUPPLIER_LOCKED,
                            data={"order_no": order.order_no})


@writes(models.PurchaseItem.quantity_l1)
@writes(models.PurchaseItem.unit_price_l1)
@writes(models.PurchaseItem.tax_rate_l1)
@writes(models.PurchaseItem.total_price_l1)
@writes(models.PurchaseOrder.total_price_l1)
def update_purchase_items(db, account_id, operator, order_id, items, supplier_id=None, payment_method=None, notes=None, status=None,
                          cash_handling=OrderCancelCashHandling.REJECT):
    """更新采购单明细 — 提取自 UpdatePurchaseOrderItemsHandler"""
    order = get_purchase_order(db, account_id, order_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": order_id})

    if items:
        _ensure_supplier_change_allowed(db, order, supplier_id)

    if len(items) == 0:
        # 整单作废形态：已发生业务的单据禁止硬删除（唯一性约束口径 4），
        # 走 canonical 取消路径（与 CancelOrder 同一条事件链），冲销统一由
        # purchase_order.cancelled 事件驱动；不在此直连 orchestrator reverse——
        # 事件侧还会再冲一次，一次作废会写出两条 purchase_order_reversal 反向流水（R2b/B-3）。
        OrderLifecycle.cancel_or_delete_purchase_order(
            db=db, account_id=account_id, operator=operator,
            order_id=order_id, delete=False, cash_handling=cash_handling,
        )
        return None

    if status == OrderStatus.CANCELLED and order.status != OrderStatus.CANCELLED:
        apply_order_cancel_cash(db, account_id, order, "purchase", cash_handling)

    reject_duplicate_products(items)

    if any(item.tax_amount_l1 is not None or item.amount_with_tax_l1 is not None for item in order.items):
        if order.source_type == OrderSourceKind.NO_INVOICE:
            # 无票单没有发票可更正：行税额 0 是无票事实的登记值，文案不引导去改发票。
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "无票采购单不支持明细编辑；无票单没有发票可更正，请取消这张采购单后按实际成交金额重新录入。"},
                ai_instruction="STOP_RETRYING. 无票采购行税额 0 是无票事实的登记值，明细编辑被拒绝时走取消重录，不要去更正发票。",
            )
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "采购单已有票面行税额，不能直接修改明细；行税额以发票行为真相源，请更正发票或红冲重录后重新生成采购单。"},
            ai_instruction="STOP_RETRYING. 发票驱动的采购行税额是真相源，不能通过采购明细编辑清空或重写。",
        )
    if any(
        it.get('tax_amount_l1') is not None or it.get('amount_with_tax_l1') is not None
        or it.get('tax_amount') is not None or it.get('amount_with_tax') is not None
        for it in items
    ):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "采购明细更新不接受行税额字段；行税额由发票行同步，不能在此填写。"},
            ai_instruction="STOP_RETRYING. 采购明细编辑不写入行税额；行税额只能来自发票行。",
        )

    from finance_orchestrator import FinanceOrchestrator
    orch = FinanceOrchestrator(db, account_id)

    old_status = order.status

    if old_status == OrderStatus.COMPLETED:
        # 部分明细更新（删部分行）的冲红-重建路线：直连 orchestrator，不发取消/
        # 删除事件；status=cancelled 是一次实质取消，冲回前先过取消池守卫
        # （R2b/B-1）；纯明细重建冲回后会按新明细重新入库，不在此列
        if status == OrderStatus.CANCELLED:
            ensure_purchase_cancel_pool_can_absorb(db, account_id, order)
        orch.reverse_purchase_order(order, operator, force=True)

    for item in order.items[:]:
        db.delete(item)
    db.flush()

    field_map = {
        'supplier_id': supplier_id,
        'payment_method': payment_method,
        'notes': notes,
        'status': status,
    }
    for k, v in field_map.items():
        if v is not None:
            setattr(order, k, v)
    new_status = order.status

    total = Decimal('0')
    for it in items:
        product = get_product(db, account_id, it['product_id'])
        if not product:
            raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND, data={"product_id": it['product_id']})
        line_total = (Decimal(str(it['quantity_l1'])) * _d(it['unit_price_l1'])).quantize(Q2, rounding=ROUND_HALF_UP)
        new_item = models.PurchaseItem(
            order_id=order.id,
            product_id=it['product_id'],
            quantity_l1=it['quantity_l1'],
            unit_price_l1=it['unit_price_l1'],
            tax_rate_l1=it['tax_rate_l1'],
            total_price_l1=line_total,
        )
        db.add(new_item)
        total += line_total

    order.total_price_l1 = total.quantize(Q2, rounding=ROUND_HALF_UP)

    if new_status == OrderStatus.COMPLETED:
        # 已完成单改明细会先冲红，重建必须绕过原正向凭证的幂等防御
        orch.record_purchase_order_completed(order, operator, force=True)

    emit("purchase_order.updated", db=db, account_id=account_id, order=order, operator=operator,
         log_action="update",
         log_detail=f"更新采购单明细 {order.order_no}: 状态={old_status}->{new_status}")
    db.flush()
    db.refresh(order)
    return order


@writes(models.PurchaseOrder.inventory_account_code_l3)
def update_purchase_fields(db, account_id, operator, order_id, cash_handling=OrderCancelCashHandling.REJECT, **fields):
    """更新采购单字段 — 提取自 UpdatePurchaseOrderFieldsHandler"""
    order = get_purchase_order(db, account_id, order_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "采购单", "order_id": order_id})

    _ensure_supplier_change_allowed(db, order, fields.get('supplier_id'))

    old_status = order.status
    requested_status = fields.get('status')
    if requested_status == OrderStatus.CANCELLED and old_status != OrderStatus.CANCELLED:
        apply_order_cancel_cash(db, account_id, order, "purchase", cash_handling)
    if requested_status == OrderStatus.COMPLETED and old_status != OrderStatus.COMPLETED:
        from policy.business_date import require_business_date_reached
        require_business_date_reached(order.purchase_date_l1)

    requested_method = fields.get('payment_method')
    if requested_method is not None and requested_method != order.payment_method:
        has_payment = db.query(models.Payment.id).filter(
            models.Payment.account_id == account_id,
            models.Payment.settled_entity_type == EntityType.PURCHASE_ORDER.value,
            models.Payment.settled_entity_id == order.id,
        ).first()
        has_advance = db.query(models.PersonalAdvance.id).filter(
            models.PersonalAdvance.account_id == account_id,
            models.PersonalAdvance.settled_entity_type == EntityType.PURCHASE_ORDER.value,
            models.PersonalAdvance.settled_entity_id == order.id,
        ).first()
        if has_payment or has_advance:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "该采购单已有付款或垫付记录，不能直接修改付款方式；请先冲红付款/取消采购后重录",
                      "order_id": order.id},
                ai_instruction="STOP_RETRYING. 已发生付款的采购单不能换付款方式，先冲红或取消后重录。",
            )
    requested_payment_status = fields.get('payment_status')
    if requested_payment_status is not None:
        snap = payable_snapshot(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)
        if snap and requested_payment_status != snap["status"]:
            if snap.get("needs_review"):
                details = (f"采购单存在退货记录但退货金额无法核对（{snap['review_reason']}），"
                           f"付款状态待核，不能手工修改；请先核对退货单、红字发票和库存冲回流水")
            else:
                details = (f"采购单付款状态由累计付款自动计算（当前 {snap['status']}，剩余应付 {snap['remaining']} 元），"
                           f"不能手工修改；请通过付款或冲红调整")
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": details,
                      "order_id": order.id, "payment_status": snap["status"],
                      "remaining": str(snap["remaining"]) if snap["remaining"] is not None else None,
                      "needs_review": bool(snap.get("needs_review"))},
                ai_instruction="STOP_RETRYING. 不要手工改付款状态；付款走 create_payment，冲红走 reverse_payment。",
            )
    inventory_code = fields.get('inventory_account_code')
    if inventory_code is not None and inventory_code not in INVENTORY_ACCOUNT_CODES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"采购存货科目“{inventory_code}”不合法，"
                             f"合法值：{legal_values_text(INVENTORY_ACCOUNT_CODES)}"},
        )
    if inventory_code is not None and inventory_code != order.inventory_account_code_l3:
        if order.status == OrderStatus.COMPLETED:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"采购单 {order.order_no} 已完成入账，不能直接改存货科目；"
                                 f"请先冲红或取消，补齐后再恢复",
                      "order_id": order.id, "current": order.inventory_account_code_l3,
                      "requested": inventory_code},
                ai_instruction="STOP_RETRYING. 已完成采购单先冲红/取消，补齐 inventory_account_code 后再恢复。",
            )
        order.inventory_account_code_l3 = inventory_code

    field_map = {
        'supplier_id': fields.get('supplier_id'),
        'payment_method': fields.get('payment_method'),
        'notes': fields.get('notes'),
        'image_url': fields.get('image_url'),
        'status': fields.get('status'),
    }
    for k, v in field_map.items():
        if v is not None:
            setattr(order, k, v)

    from finance_orchestrator import FinanceOrchestrator
    orch = FinanceOrchestrator(db, account_id)

    new_status = order.status
    if old_status == OrderStatus.COMPLETED and new_status == OrderStatus.CANCELLED:
        # 改状态取消也是整单冲回，与取消事件路径共用池吸收守卫（R2b/B-1）
        ensure_purchase_cancel_pool_can_absorb(db, account_id, order)
        orch.reverse_purchase_order(order, operator, force=True)
    elif new_status == OrderStatus.COMPLETED and old_status != OrderStatus.COMPLETED:
        # 未完成单（含取消后恢复）置完成必须入账；恢复场景需 force 绕过原正向凭证幂等
        orch.record_purchase_order_completed(order, operator, force=True)

    emit("purchase_order.updated", db=db, account_id=account_id, order=order, operator=operator,
         log_action="update",
         log_detail=f"更新采购单字段 {order.order_no}: 状态={old_status}->{new_status}")
    db.flush()
    return order

"""红字发票按行级联：实物退货/折让/错误更正共用一套取数。"""
from datetime import date, datetime, time
from decimal import Decimal
from typing import List

import models
from accounting_engine import AccountingEngine
from crud.orders import get_first_purchase_stock_move
from engine_finance import FinanceEngine
from engine_inventory import InventoryEngine
from errors import BusinessError, ErrorCode
from domain.line_tax import resolve_line_tax
from finance_integration import post_journal
from services.return_allocation import allocate_return
from services.purchase_pool_guard import ensure_purchase_return_line_can_absorb
from services.taxpayer_history import resolve_identity_record
from utils import Q2
from utils.price import HALF_CENT_THRESHOLD, MONEY_TOLERANCE, with_tax_from, ROUND_HALF_UP
from operation_result import EntityType

_accounting = AccountingEngine()


def _d(value) -> Decimal:
    if value is None:
        return Decimal("0")
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _dt(value) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    return datetime.strptime(str(value)[:10], "%Y-%m-%d")


def _original_every_item(db, invoice, original_item_id):
    item = db.get(models.InvoiceItem, original_item_id)
    if item is None or item.invoice_id != invoice.id:
        raise BusinessError(
            code=ErrorCode.RED_INVOICE_LINE_LINK_REQUIRED,
            data={"line": original_item_id},
        )
    return item


def _sale_original_cost(db, account_id, order, item):
    move = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == EntityType.SALE_ORDER.value,
        models.StockMove.source_id == order.id,
        models.StockMove.product_id == item.product_id,
        models.StockMove.quantity_l1 < 0,
    ).order_by(models.StockMove.id).first()
    if move:
        return abs(_d(move.total_cost_l2))
    order_item = next((it for it in order.items if it.product_id == item.product_id), None)
    if order_item and order_item.unit_cost_l2 is not None:
        return (abs(_d(order_item.unit_cost_l2)) * abs(_d(order_item.quantity_l1))).quantize(Q2, rounding=ROUND_HALF_UP)
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"找不到原销售锁定成本: 商品 {item.product_id}"},
    )


def _cascade_purchase(db, account_id, operator, invoice, red_invoice):
    order = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.id == invoice.related_order_id,
        models.PurchaseOrder.account_id == account_id,
    ).first()
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "采购单", "order_id": invoice.related_order_id})
    from services.personal_advance_link import (
        close_purchase_advance,
        ensure_purchase_advance_can_reverse,
        get_linked_purchase_advance,
    )
    linked_advance = get_linked_purchase_advance(db, account_id, order.id)
    if linked_advance and not linked_advance.is_reversed:
        ensure_purchase_advance_can_reverse(db, account_id, order)
    finance = FinanceEngine(db, account_id)
    enable_vat = finance.input_vat_deductible(order)
    posting_dt = _dt(red_invoice.booked_date_l1)
    eng = InventoryEngine(db)
    total_cost = Decimal("0")
    total_tax = Decimal("0")
    total_gross = Decimal("0")
    # 退货池吸收守卫的跨行累计缓存（与整单取消守卫同口径，R2b/B-2）
    available_pool = {}
    lines = []

    for red_item in sorted(red_invoice.items, key=lambda it: it.id):
        original_item = _original_every_item(db, invoice, red_item.original_invoice_item_id)
        order_item = next((it for it in order.items
                           if it.product_id == red_item.product_id), None)
        if order_item is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"红字行商品 {red_item.product_id} 不在原采购单中"},
            )
        quantity = abs(_d(red_item.quantity_l1))
        red_net = abs(_d(red_item.total_price_l1))
        red_tax = abs(_d(red_item.tax_amount_l1))
        red_gross = abs(_d(red_item.amount_with_tax_l1))

        if red_invoice.change_type_l1 == "allowance":
            if red_net > HALF_CENT_THRESHOLD:
                raise BusinessError(
                    code=ErrorCode.RED_INVOICE_PURCHASE_ALLOWANCE_UNSUPPORTED,
                    data={"amount": red_net},
                )
            if not enable_vat and red_tax > MONEY_TOLERANCE:
                raise BusinessError(
                    code=ErrorCode.RED_INVOICE_AMOUNT_MISMATCH,
                    data={"invoice_no": red_invoice.invoice_no,
                          "diff": str(red_tax)},
                )
            if (red_gross - red_tax).copy_abs() > MONEY_TOLERANCE:
                raise BusinessError(
                    code=ErrorCode.RED_INVOICE_AMOUNT_MISMATCH,
                    data={"invoice_no": red_invoice.invoice_no,
                          "diff": str((red_gross - red_tax).quantize(Q2, rounding=ROUND_HALF_UP))},
                )
            total_tax += red_tax if enable_vat else Decimal("0")
            total_gross += red_gross
            lines.append(f"采购折让 商品{red_item.product_id} 税额{red_tax}")
            continue

        if quantity <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"采购退货行数量必须大于 0: 商品 {red_item.product_id}"},
            )
        original_move = get_first_purchase_stock_move(
            db, account_id, order.id, order_item.product_id)
        original_cost = _accounting.purchase_original_line_cost(
            movement_cost=(original_move.total_cost_l2 if original_move else None),
            movement_present=original_move is not None,
            line_net=order_item.total_price_l1,
            line_gross=order_item.amount_with_tax_l1,
            header_gross=order.total_price_l1,
            line_count=len(order.items),
            enable_vat_deduction=enable_vat,
            product_id=order_item.product_id,
        )
        original_tax = (abs(resolve_line_tax(
            original_item.tax_amount_l1,
            line_count=len(invoice.items),
            header_tax=invoice.tax_amount_l1,
            missing_code=ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED,
            missing_data={"field": "InvoiceItem.tax_amount_l1",
                          "product_id": red_item.product_id},
        )) if enable_vat else Decimal("0"))
        allocation = allocate_return(
            db,
            account_id=account_id,
            order_type=EntityType.PURCHASE_ORDER.value,
            order_id=order.id,
            product_id=red_item.product_id,
            return_type=EntityType.INVOICE.value,
            return_id=red_invoice.id,
            return_date=red_invoice.booked_date_l1,
            quantity=quantity,
            original_quantity=order_item.quantity_l1,
            original_cost=original_cost,
            original_tax=original_tax,
            basis={"source": "red_invoice", "red_invoice_no": red_invoice.invoice_no,
                   "original_invoice_item_id": original_item.id},
        )
        cost = allocation.current_cost
        tax = red_tax if enable_vat else Decimal("0")
        gross = with_tax_from(cost, tax)
        if (gross - red_gross).copy_abs() > MONEY_TOLERANCE:
            raise BusinessError(
                code=ErrorCode.RED_INVOICE_AMOUNT_MISMATCH,
                data={"invoice_no": red_invoice.invoice_no,
                      "diff": str((red_gross - gross).quantize(Q2, rounding=ROUND_HALF_UP))},
            )
        # 冲回前先过池吸收守卫：冲回金额超过剩余库存价值时拒绝（R2b/B-2）
        ensure_purchase_return_line_can_absorb(
            db, account_id, order, red_item.product_id, cost, available_pool)
        eng.reverse(
            account_id=account_id,
            product_id=red_item.product_id,
            quantity=int(quantity),
            unit_cost=_d(order_item.unit_price_l1),
            source_type=EntityType.PURCHASE_ORDER.value,
            source_id=order.id,
            operator=operator,
            source_id_override=red_invoice.id,
            cause_source_type=EntityType.INVOICE.value, cause_source_id=red_invoice.id,
            move_date=posting_dt,
            total_cost_override=cost,
        )
        total_cost += cost
        total_tax += tax
        total_gross += gross
        lines.append(
            f"采购退货 商品{red_item.product_id} 数量{quantity} 成本{cost} 税额{tax}")

    if total_gross > 0:
        post_journal(db, account_id, EntityType.PURCHASE_RETURN.value, {
            "partner_id": order.supplier_id or 0,
            "total_with_tax": total_gross.quantize(Q2, rounding=ROUND_HALF_UP),
            "inventory_cost_return": total_cost.quantize(Q2, rounding=ROUND_HALF_UP),
            "tax_return": total_tax.quantize(Q2, rounding=ROUND_HALF_UP),
            "enable_vat_deduction": enable_vat,
            "source_model": EntityType.INVOICE.value,
            "source_id": red_invoice.id,
            "date": posting_dt,
        })
    if linked_advance and not linked_advance.is_reversed:
        from services.red_invoice import red_covers_original
        if not red_covers_original(db, invoice):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"采购单 #{order.id} 存在个人垫付明细 {linked_advance.advance_no}，"
                      f"部分退货的垫付冲减需整单处理：请先冲红偿还记录，再整单冲红采购后重录",
                      "purchase_order_id": order.id, "advance_id": linked_advance.id},
                ai_instruction="STOP_RETRYING. 个人垫付采购暂不支持部分退货冲减，请整单冲红后重新录入。",
            )
        close_purchase_advance(db, account_id, order)
        lines.append("个人垫付明细已随采购整单冲红关账")
    from services.payable_status import recalculate_payment_status
    recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)
    return lines or ["红字采购行无金额"]


def _cascade_sale(db, account_id, operator, invoice, red_invoice):
    order = db.query(models.SaleOrder).filter(
        models.SaleOrder.id == invoice.related_order_id,
        models.SaleOrder.account_id == account_id,
    ).first()
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "销售单", "order_id": invoice.related_order_id})
    posting_dt = _dt(red_invoice.booked_date_l1)
    account = db.get(models.Account, account_id)
    taxpayer_type = resolve_identity_record(db, account, posting_dt)["taxpayer_type_l3"]
    eng = InventoryEngine(db)
    total_cost = Decimal("0")
    total_net = Decimal("0")
    total_tax = Decimal("0")
    total_gross = Decimal("0")
    lines = []

    for red_item in sorted(red_invoice.items, key=lambda it: it.id):
        original_item = _original_every_item(db, invoice, red_item.original_invoice_item_id)
        order_item = next((it for it in order.items
                           if it.product_id == red_item.product_id), None)
        if order_item is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"红字行商品 {red_item.product_id} 不在原销售单中"},
            )
        quantity = abs(_d(red_item.quantity_l1))
        red_net = abs(_d(red_item.total_price_l1))
        red_tax = abs(_d(red_item.tax_amount_l1))
        red_gross = abs(_d(red_item.amount_with_tax_l1))
        total_net += red_net
        total_tax += red_tax
        total_gross += red_gross

        if red_invoice.change_type_l1 == "allowance":
            if quantity != 0:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "销售折让不退货，红字行数量必须为 0"},
                )
            lines.append(f"销售折让 商品{red_item.product_id} 净额{red_net} 税额{red_tax}")
            continue

        if quantity <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"销售退货行数量必须大于 0: 商品 {red_item.product_id}"},
            )
        original_cost = _sale_original_cost(db, account_id, order, order_item)
        allocation = allocate_return(
            db,
            account_id=account_id,
            order_type=EntityType.SALE_ORDER.value,
            order_id=order.id,
            product_id=red_item.product_id,
            return_type=EntityType.INVOICE.value,
            return_id=red_invoice.id,
            return_date=red_invoice.booked_date_l1,
            quantity=quantity,
            original_quantity=order_item.quantity_l1,
            original_cost=original_cost,
            original_tax=Decimal("0"),
            basis={"source": "red_invoice", "red_invoice_no": red_invoice.invoice_no,
                   "tax_source": "red_invoice",
                   "original_invoice_item_id": original_item.id},
        )
        cost = allocation.current_cost
        eng.reverse(
            account_id=account_id,
            product_id=red_item.product_id,
            quantity=int(quantity),
            unit_cost=_d(order_item.unit_cost_l2),
            source_type=EntityType.SALE_ORDER.value,
            source_id=order.id,
            operator=operator,
            source_id_override=red_invoice.id,
            cause_source_type=EntityType.INVOICE.value, cause_source_id=red_invoice.id,
            move_date=posting_dt,
            total_cost_override=cost,
        )
        total_cost += cost
        lines.append(
            f"销售退货 商品{red_item.product_id} 数量{quantity} 成本{cost} 收入{red_net}")

    if total_gross > 0:
        # 凭证事实来源是红票本身：source_model=invoice、source_id=红票 id，
        # 按红票查得回 invoices 表（trace 票号反查口径）；move_type 仍是
        # sale_return，走销售退货冲红科目模板，两者是两个字段。
        post_journal(db, account_id, EntityType.SALE_RETURN.value, {
            "partner_id": order.customer_id or 0,
            "total_with_tax": total_gross.quantize(Q2, rounding=ROUND_HALF_UP),
            "total_without_tax": total_net.quantize(Q2, rounding=ROUND_HALF_UP),
            "tax_amount": total_tax.quantize(Q2, rounding=ROUND_HALF_UP),
            "cost_return": total_cost.quantize(Q2, rounding=ROUND_HALF_UP),
            "taxpayer_type": taxpayer_type,
            "source_model": EntityType.INVOICE.value,
            "source_id": red_invoice.id,
            "date": posting_dt,
        })
    from services.receivable_status import recalculate_sale_order_status
    recalculate_sale_order_status(db, account_id, order.id)
    return lines or ["红字销售行无金额"]


def cascade_red_lines(db, account_id, operator, invoice, red_invoice, reason="") -> List[str]:
    if invoice.related_order_type == EntityType.PURCHASE_ORDER.value:
        return _cascade_purchase(db, account_id, operator, invoice, red_invoice)
    if invoice.related_order_type == EntityType.SALE_ORDER.value:
        return _cascade_sale(db, account_id, operator, invoice, red_invoice)
    return []

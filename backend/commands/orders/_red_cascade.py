"""红字发票按行级联：实物退货/折让/错误更正共用一套取数。"""
from datetime import date, datetime, time
from decimal import Decimal
from typing import List

import models
from engine_inventory import InventoryEngine
from errors import BusinessError, ErrorCode
from finance_integration import post_journal
from services.return_allocation import allocate_return
from services.purchase_pool_guard import ensure_purchase_return_line_can_absorb
from services.taxpayer_history import resolve_identity_record
from utils import Q2
from utils.price import HALF_CENT_THRESHOLD, MONEY_TOLERANCE, with_tax_from, ROUND_HALF_UP
from operation_result import EntityType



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


def _cascade_purchase(db, account_id, operator, invoice, red_invoice, order):
    from services.personal_advance_link import (
        ensure_purchase_advance_can_reverse,
        get_linked_purchase_advance,
    )
    linked_advance = get_linked_purchase_advance(db, account_id, order.id)
    if linked_advance and not linked_advance.is_reversed:
        ensure_purchase_advance_can_reverse(db, account_id, order)
    from services.purchase_effective_basis import effective_purchase_basis
    effective=effective_purchase_basis(db,account_id,order,as_of=red_invoice.booked_date_l1)
    enable_vat=effective["vat"]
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
        actual_line=effective["lines"][order_item.product_id]
        original_move=actual_line["stock"]
        original_cost=actual_line["cost"]
        original_tax=actual_line["tax"]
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
                   "original_invoice_item_id": original_item.id,
                   "original_move_id":original_move.id if original_move else None,
                   "supplement_voucher_id":effective["supplement"].id if effective["supplement"] else None},
        )
        cost = allocation.current_cost
        tax = red_tax if enable_vat else Decimal("0")
        gross = with_tax_from(cost, tax)
        if gross!=red_gross:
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
            # 一次性真实来源：不要默认把材料或个人垫付退货记到商品/供应商应付。
            "source_account_id": account_id,
            "original_purchase_id": order.id,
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
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"按行红票不能关闭整笔实际垫付，需正式完整原凭证反向或明确责任更正"})
    from services.payable_status import recalculate_payment_status
    recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)
    return lines or ["红字采购行无金额"]


def _cascade_sale(db, account_id, operator, invoice, red_invoice, order):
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


def cascade_red_lines(db, account_id, operator, invoice, red_invoice, order) -> List[str]:
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    frame=db.info.get(IMPACT_FRAME_KEY)
    if frame is None or frame.plan.command_name!="PostRedInvoiceAdjustment" or frame.cmd.red_invoice_id!=red_invoice.id or frame.cmd.original_invoice_id!=invoice.id:
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"按行红票须由实际正式原票反向子命令执行"})
    purchase = invoice.related_order_type == EntityType.PURCHASE_ORDER.value
    cascade = _cascade_purchase if purchase else _cascade_sale
    return cascade(db, account_id, operator, invoice, red_invoice, order)

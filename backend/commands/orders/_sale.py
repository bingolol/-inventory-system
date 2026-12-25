"""销售单领域规则/校验 — 被 _order.py 的参数化命令调用"""

from datetime import datetime
from decimal import Decimal

import models
from enums import ENUM_LABELS, OrderCancelCashHandling, OrderSourceKind, OrderStatus
from events import emit
from domain.sale_order import SaleOrderDomain
from commands.orders._invoice_lines import reject_duplicate_products
from ._lifecycle import OrderLifecycle
from crud.products import get_product
from crud.orders import get_sale_order
from crud.invoice_linkage import has_invoice
from models_finance import AccountMove
from services.accounting_periods import get_ledger, is_period_closed, period_label
from utils import _d, Q2
from utils.price import ROUND_HALF_UP, minus, with_tax_from
from utils.sequencer import next_order_no
from errors import BusinessError, ErrorCode
from engine_inventory import InventoryEngine
from services.receivable_status import (
    received_amount, recalculate_sale_order_status, snapshot as receivable_snapshot,
)
from services.order_cancel_guard import ensure_order_cancel_allowed
from schemas.order import NoInvoiceSaleItem
from ._no_invoice_sale import needs_explicit_sale_rate, prepare_sale_lines
from services.return_allocation import new_return_source, allocate_return
from services.taxpayer_history import resolve_identity_record
from lineage import writes
from operation_result import EntityType




def validate_sale_items(db, account_id, items):
    """校验销售单商品 — 提取自 CreateSaleOrderHandler / UpdateSaleOrderItemsHandler"""
    reject_duplicate_products(items)
    for it in items:
        product = get_product(db, account_id, it['product_id'])
        if not product:
            raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND, data={"product_id": it['product_id']})


def locked_reverse_cost(move, source_type: str, source_id: int, product_id: int):
    """D-9: 冲回成本必须取原流水锁定的 unit_cost_l2；缺失或不一致时显式报错。

    引擎写出的流水满足 `unit_cost_l2 == total_cost_l2 / |quantity_l1|`，因此
    「unit_cost_l2 为 0/空而 total_cost_l2 非 0」只可能来自手工、迁移或损坏数据。
    此时按 0 冲回会让收入或库存冲了而成本没冲，虚增利润且不报错。
    禁止回退 `Inventory.average_cost_l4`：期间若有新采购/新销售，会产生
    无会计意义的"退货差异"并污染利润表。
    """
    label = "销售出库" if source_type == EntityType.SALE_ORDER.value else "采购入库"
    base = {"source_type": source_type, "source_id": source_id, "product_id": product_id}
    if move is None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={**base, "details": f"找不到原{label}流水，无法按历史成本冲回"},
            ai_instruction=(
                f"STOP_RETRYING. 该商品在 {source_type}#{source_id} 下没有库存流水。"
                "禁止按 0 冲回成本（会虚增利润）。请人工核对 StockMove 流水后重试。"
            ),
        )
    unit_cost = _d(move.unit_cost_l2)
    total_cost = _d(move.total_cost_l2)
    if unit_cost == 0 and total_cost != 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={**base,
                  "details": f"原{label}流水成本快照不一致：unit_cost_l2 未锁定（为 0）"
                             f"但 total_cost_l2 为 {total_cost}"},
            ai_instruction=(
                "STOP_RETRYING. 该流水 unit_cost_l2 未锁定而 total_cost_l2 非 0，属手工/迁移/损坏数据。"
                "禁止按 0 冲回成本（会虚增利润），请人工核对并修复该 StockMove 后重试。"
            ),
        )
    return unit_cost


def _check_return_documents(db, ledger_id, previous, vat_code):
    """逐单核对历史凭证，不能把缺凭证、别的科目或待核对的价税当作本次的舍入尾差。"""
    from account_codes import ACCOUNTS_RECEIVABLE, MAIN_BUSINESS_INCOME
    from utils.price import minus

    if not previous:
        return
    move, line, account = models.AccountMove, models.AccountMoveLine, models.LedgerAccount
    rows = db.query(move.source_id, move.id, account.code, line.debit_l2, line.credit_l2).join(
        line, line.move_id == move.id).join(account, account.id == line.ledger_account_id).filter(
        move.ledger_id == ledger_id, account.ledger_id == ledger_id,
        move.source_type == EntityType.SALE_RETURN.value, move.source_id.in_(previous),
        move.state == "posted", account.code.in_([ACCOUNTS_RECEIVABLE, MAIN_BUSINESS_INCOME, vat_code]),
    ).all()
    seen = {}
    for document_id, move_id, code, debit, credit in rows:
        by_move = seen.setdefault(document_id, {})
        by_move.setdefault(move_id, {}).setdefault(code, []).append((debit, credit))
    for document_id, (gross, net) in previous.items():
        vouchers = seen.get(document_id, {})
        if len(vouchers) == 1:
            lines = next(iter(vouchers.values()))
            expected = {ACCOUNTS_RECEIVABLE: (0, gross), MAIN_BUSINESS_INCOME: (net, 0),
                        vat_code: (minus(gross, net), 0)}
            if all(lines.get(k, [(0, 0)]) == [v] for k, v in expected.items()):
                continue
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "原退货单与已过账凭证价税不一致，请先核对，不自动补差。"},
        )


def _unbilled_line_return(db, account_id, order, line, order_total, order_tax, taxpayer_type):
    """单一库存商品，无票又未补票：用 #104 累计数量分摊原价税，减去已经实际冲回的金额。

    退货单头是含税金额，行是未税金额。老批次按原数据扣除，不重算、不改旧单；
    一旦已有票据，不在这里替代原票据口径。
    """
    from sqlalchemy.orm import selectinload

    from accounting_engine import AccountingEngine
    from account_codes import VAT_OUTPUT, VAT_SMALL_SCALE
    from enums import TaxpayerType
    from finance_integration import get_or_create_ledger_id
    from services.return_allocation import prior_allocation
    from utils.price import minus, without_tax_from

    item = order.items[0]
    prior = prior_allocation(db, account_id, EntityType.SALE_ORDER.value,
                             order.id, item.product_id)
    ledger_id = get_or_create_ledger_id(db, account_id)
    previous = db.query(models.SaleReturn).options(
        selectinload(models.SaleReturn.items)
    ).filter_by(ledger_id=ledger_id,
                original_order_id=order.id).all()

    def inconsistent():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "无法核对原销售及历次退货的数量或价税，请先核对原单和退货记录。"},
        )

    prior_qty = 0
    prior_gross = prior_net = Decimal("0")
    amounts = {}
    for document in previous:
        if len(document.items) != 1:
            inconsistent()
        row = document.items[0]
        if (row.product_id != item.product_id or row.quantity_l1 <= 0
                or not 0 <= row.total_price_l1 <= document.total_with_tax_l1):
            inconsistent()
        prior_qty += row.quantity_l1
        prior_gross += document.total_with_tax_l1
        prior_net += row.total_price_l1
        amounts[document.id] = document.total_with_tax_l1, row.total_price_l1
    if prior_qty != prior["quantity"]:
        inconsistent()

    vat_code = VAT_SMALL_SCALE if taxpayer_type == TaxpayerType.SMALL_SCALE else VAT_OUTPUT
    _check_return_documents(db, ledger_id, amounts, vat_code)
    cumulative = prior_qty + line["quantity_l1"]
    if cumulative > item.quantity_l1:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"累计退货数量 {cumulative} 超过原数量 {item.quantity_l1}；请核对已退货记录"},
        )
    target = AccountingEngine().cumulative_return_target
    gross = minus(target(order_total, item.quantity_l1, cumulative), prior_gross)
    tax = minus(target(order_tax, item.quantity_l1, cumulative), minus(prior_gross, prior_net))
    if not 0 <= tax <= gross:
        inconsistent()
    return without_tax_from(gross, tax), tax


def return_sale_order(db, account_id, operator, order_id, return_date, reason, items,
                      red_invoice_id=None):
    """销售退货 — 提取自 ReturnSaleOrderHandler"""
    from finance_integration import post_journal, get_or_create_ledger_id
    StockMove = models.StockMove

    order = get_sale_order(db, account_id, order_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "销售单", "order_id": order_id})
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
                            data={"order_type": "销售退货单"})

    original_qty_map = {item.product_id: item.quantity_l1 for item in order.items}
    for ret in items:
        pid = ret['product_id']
        if pid not in original_qty_map:
            raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND,
                                data={"product_id": pid, "details": "商品不在原销售单中"})
        if ret['quantity'] > original_qty_map[pid]:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"退货数量 {ret['quantity']} 超过原销售数量 {original_qty_map[pid]}"},
                ai_instruction=f"STOP_RETRYING. 商品 ID={pid} 原销售 {original_qty_map[pid]} 件，退货不能超过此数量。"
            )

    original_invoice = db.query(models.Invoice).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.direction == "out",
        models.Invoice.related_order_type == EntityType.SALE_ORDER.value,
        models.Invoice.related_order_id == order.id,
        models.Invoice.is_reversed == False,
    ).order_by(models.Invoice.id.desc()).first()
    red_invoice = None
    if red_invoice_id:
        from services.red_invoice import red_covers_original
        red_invoice = db.query(models.Invoice).filter(
            models.Invoice.id == red_invoice_id,
            models.Invoice.account_id == account_id,
        ).first()
        if not red_invoice:
            raise BusinessError(code=ErrorCode.INVOICE_NOT_FOUND,
                                data={"invoice_id": red_invoice_id})
        if (original_invoice is None
                or red_invoice.related_original_invoice_id != original_invoice.id):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "红字发票未关联本销售单对应的原蓝票"},
            )
        if red_invoice.booked_date_l1 is not None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"红字发票 {red_invoice.invoice_no} 已入账，不能重复使用"},
            )
        if red_invoice.review_status_l1 == "pending":
            raise BusinessError(
                code=ErrorCode.RED_INVOICE_REVIEW_REQUIRED,
                data={"invoice_no": red_invoice.invoice_no,
                      "reason": red_invoice.review_reason_l1 or "待人工确认"},
            )
        red_qty = {}
        for red_item in red_invoice.items:
            red_qty[red_item.product_id] = (
                red_qty.get(red_item.product_id, 0) + abs(int(red_item.quantity_l1)))
        return_qty = {row["product_id"]: int(row["quantity"]) for row in items}
        if red_qty and red_qty != return_qty:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "红字发票行数量与本次退货数量不一致，不能直接使用"},
            )

    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    taxpayer_type = resolve_identity_record(db, account, return_date)["taxpayer_type_l3"]

    total_with_tax_ret = Decimal("0")
    total_without_tax_ret = Decimal("0")
    tax_amount_ret = Decimal("0")
    cost_return = Decimal("0")
    eng = InventoryEngine(db)
    return_dt = (datetime.fromisoformat(return_date)
                 if isinstance(return_date, str) else return_date)
    if not isinstance(return_dt, datetime):
        return_dt = datetime.combine(return_dt, datetime.min.time())
    total_revenue_ret = Decimal("0")
    allocations = []
    # 退货单要等金额齐备才能建（total_with_tax_l1 不许占位），所以循环拆两遍：
    # 第一遍只做校验与金额归集，把需要冲库存的行记进 reverse_plan；
    # 第二遍在 SaleReturn 落库拿到真实 id 之后再写分摊与反向流水。
    return_lines = []
    reverse_plan = []

    for ret in items:
        pid = ret['product_id']
        qty_ret = _d(ret['quantity'])
        if qty_ret <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "退货数量必须大于 0", "product_id": pid},
            )
        orig_item = next((it for it in order.items if it.product_id == pid), None)
        if not orig_item:
            continue

        product = db.query(models.Product).filter(
            models.Product.id == pid,
            models.Product.account_id == account_id,
        ).first()
        if product and product.track_inventory_l3:
            move = db.query(StockMove).filter(
                StockMove.source_type == EntityType.SALE_ORDER.value,
                StockMove.source_id == order.id,
                StockMove.product_id == pid,
            ).first()
            unit_cost = locked_reverse_cost(move, EntityType.SALE_ORDER.value, order.id, pid)
            original_cost = _d(move.total_cost_l2).copy_abs()
            reverse_plan.append({
                "product_id": pid,
                "quantity": qty_ret,
                "unit_cost": unit_cost,
                "original_cost": original_cost,
                "original_quantity": orig_item.quantity_l1,
                "original_move_id": move.id if move else None,
            })

        line_total = _d(orig_item.total_price_l1)
        denom = _d(orig_item.quantity_l1)
        if denom <= 0:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "退货时商品数量为0或负数", "product_id": pid, "quantity": str(denom)})
        ratio = qty_ret / denom
        revenue_ret = line_total * ratio
        total_revenue_ret += revenue_ret
        return_lines.append({
            "product_id": pid,
            "quantity_l1": int(qty_ret),
            "unit_price_l1": orig_item.unit_price_l1,
            "tax_rate_l1": orig_item.tax_rate_l1,
            "total_price_l1": revenue_ret.quantize(Q2, rounding=ROUND_HALF_UP),
        })

    total_revenue_ret = total_revenue_ret.quantize(Q2, rounding=ROUND_HALF_UP)
    # B 类（§2.9）：单头税额/价税合计的 NULL 是「不知道」，缺值当 0 会静默改写退货税额
    if order.tax_amount_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "tax_amount_l1", "field_label": "销售单税额"},
        )
    if order.total_price_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "total_price_l1", "field_label": "销售单价税合计"},
        )
    order_tax = Decimal(str(order.tax_amount_l1))
    order_total = Decimal(str(order.total_price_l1))
    order_revenue = order_total - order_tax  # 不含税营收
    if order_tax and order_revenue and order_revenue != Decimal('0'):
        tax_ratio = total_revenue_ret / order_revenue
        expected_tax = (order_tax * tax_ratio).quantize(Q2, rounding=ROUND_HALF_UP)
    else:
        expected_tax = Decimal('0')
    if (order.source_type == OrderSourceKind.NO_INVOICE
            and original_invoice is None and red_invoice is None
            and len(order.items) == len(reverse_plan) == len(return_lines) == 1
            and order_total > 0 and 0 <= order_tax <= order_total
            and order.items[0].total_price_l1 == order_revenue
            and not db.query(models.Invoice.id).filter_by(
                account_id=account_id, direction="out",
                related_order_type=EntityType.SALE_ORDER.value, related_order_id=order.id,
            ).first()):
        total_revenue_ret, expected_tax = _unbilled_line_return(
            db, account_id, order, return_lines[0], order_total, order_tax, taxpayer_type)
        return_lines[0]["total_price_l1"] = total_revenue_ret
    tax_amount_ret = expected_tax
    actual_tax = None
    tax_difference = None
    if red_invoice is not None:
        if red_invoice.items:
            actual_net = sum(
                (abs(_d(item.total_price_l1)) for item in red_invoice.items),
                Decimal("0"),
            ).quantize(Q2, rounding=ROUND_HALF_UP)
            actual_tax = sum(
                (abs(_d(item.tax_amount_l1)) for item in red_invoice.items),
                Decimal("0"),
            ).quantize(Q2, rounding=ROUND_HALF_UP)
            actual_gross = sum(
                (abs(_d(item.amount_with_tax_l1)) for item in red_invoice.items),
                Decimal("0"),
            ).quantize(Q2, rounding=ROUND_HALF_UP)
        else:
            actual_net = abs(_d(red_invoice.amount_without_tax_l1)).quantize(Q2, rounding=ROUND_HALF_UP)
            actual_tax = abs(_d(red_invoice.tax_amount_l1)).quantize(Q2, rounding=ROUND_HALF_UP)
            actual_gross = abs(_d(red_invoice.amount_with_tax_l1)).quantize(Q2, rounding=ROUND_HALF_UP)
        total_revenue_ret = actual_net
        tax_amount_ret = actual_tax
        total_with_tax_ret = actual_gross
        tax_difference = (actual_tax - expected_tax).quantize(Q2, rounding=ROUND_HALF_UP)
        red_invoice.booked_date_l1 = return_dt.date()
        if original_invoice is not None:
            from services.red_invoice import red_covers_original
            if red_covers_original(db, original_invoice):
                original_invoice.is_reversed = True
                original_invoice.reversed_at = datetime.now()

    tax_info = {
        "tax_source": "red_invoice" if red_invoice is not None else "estimated",
        "red_invoice_id": red_invoice.id if red_invoice is not None else None,
        "expected_tax": str(expected_tax),
        "actual_tax": str(actual_tax) if actual_tax is not None else None,
        "tax_difference": str(tax_difference) if tax_difference is not None else None,
        "red_invoice_pending": red_invoice is None,
    }
    if red_invoice is None:
        total_with_tax_ret = total_revenue_ret + tax_amount_ret
    total_without_tax_ret = total_revenue_ret

    # 退货单金额齐备后一次落库：total_with_tax_l1 与过账用的 total_with_tax 是同一个值，
    # 分摊与反向流水的来源标识都指向 sale_returns.id（可回查原表）。
    sale_return = models.SaleReturn(
        ledger_id=get_or_create_ledger_id(db, account_id),
        return_no=next_order_no(db, account_id, "XT", return_dt),
        original_order_id=order.id,
        customer_id=order.customer_id,
        total_with_tax_l1=total_with_tax_ret,
        return_date_l1=return_dt,
        reason=reason,
    )
    ref = new_return_source(db, sale_return, EntityType.SALE_RETURN)
    for line in return_lines:
        db.add(models.SaleReturnItem(return_id=sale_return.id, **line))
    db.flush()

    for plan in reverse_plan:
        allocation = allocate_return(
            db,
            account_id=account_id,
            order_type=EntityType.SALE_ORDER.value,
            order_id=order.id,
            product_id=plan["product_id"],
            return_type=EntityType.SALE_RETURN.value,
            return_id=sale_return.id,
            return_date=return_dt.date(),
            quantity=plan["quantity"],
            original_quantity=plan["original_quantity"],
            original_cost=plan["original_cost"],
            original_tax=Decimal("0"),
            basis={"source": "return_sale_order",
                   "original_move_id": plan["original_move_id"],
                   "cost_source": "locked_sale_cost"},
        )
        allocations.append(allocation)
        eng.reverse(
            account_id=account_id,
            product_id=plan["product_id"],
            quantity=int(plan["quantity"]),
            unit_cost=plan["unit_cost"],
            source_type=EntityType.SALE_ORDER.value,
            source_id=order.id,
            operator=operator,
            source_id_override=sale_return.id,
            move_date=return_dt,
            total_cost_override=allocation.current_cost,
            cause_source_type=EntityType.SALE_RETURN.value,
            cause_source_id=sale_return.id,
        )
        cost_return += allocation.current_cost

    for allocation in allocations:
        allocation.basis_json = {
            **(allocation.basis_json or {}),
            **tax_info,
        }
    order.return_tax_info = tax_info
    cost_return = cost_return.quantize(Q2, rounding=ROUND_HALF_UP)

    move = post_journal(db, account_id, EntityType.SALE_RETURN.value, {
        "partner_id": order.customer_id or 0,
        "total_with_tax": total_with_tax_ret,
        "total_without_tax": total_without_tax_ret,
        "tax_amount": tax_amount_ret,
        "cost_return": cost_return,
        "taxpayer_type": taxpayer_type,
        "source_model": ref.source_type,
        "source_id": ref.source_id,
        "date": return_date,
    })

    sale_return.move_id = move.id
    sale_return.status = move.state
    emit("sale_order.returned", db=db, account_id=account_id, order=order,
         operator=operator, return_amount=total_with_tax_ret,
         log_action="return",
         log_detail=(
             f"销售退货 {order.order_no}: 退货金额={total_with_tax_ret}, "
             f"税额来源={'红票' if red_invoice is not None else '预计（红票待取得）'}, "
             f"预计税额={expected_tax}, 实际红票税额={actual_tax}, "
             f"差异={tax_difference}, 原因={reason or '未提供'}"
         ))
    recalculate_sale_order_status(db, account_id, order.id)
    db.flush()
    return order


def restore_sale_order(db, account_id, operator, order_id):
    """恢复销售单 — 提取自 RestoreSaleOrderHandler"""
    order = get_sale_order(db, account_id, order_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": order_id})
    if order.status != OrderStatus.CANCELLED:
        raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE, data={"status": order.status, "action": "恢复"})

    from policy.business_date import require_business_date_reached
    require_business_date_reached(order.sale_date_l1)

    old_status = order.status
    domain = SaleOrderDomain.from_orm(order)
    violations = domain.validate()
    if violations:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": f"销售单校验失败: {'; '.join(violations)}"})
    domain.transition_to(OrderStatus.COMPLETED)
    order.status = domain.status

    emit("sale_order.restored", db=db, account_id=account_id, order=order,
         operator=operator, old_status=old_status,
         log_action="update",
         log_detail=f"恢复销售单 {order.order_no}: 状态={old_status}->completed")
    db.flush()
    return order


def _has_returns(db, order):
    ledger = get_ledger(db, order.account_id)
    return ledger is not None and db.query(models.SaleReturn.id).filter_by(
        ledger_id=ledger.id, original_order_id=order.id).first() is not None


def _customer_locked(db, order):
    kind = EntityType.SALE_ORDER.value
    if order.status == OrderStatus.COMPLETED or has_invoice(db, order.account_id, kind, order.id):
        return True
    if db.query(models.Receipt.id).filter_by(
            account_id=order.account_id, settled_entity_type=kind, settled_entity_id=order.id).first():
        return True
    ledger = get_ledger(db, order.account_id)
    return _has_returns(db, order) or (ledger is not None and db.query(AccountMove.id).filter_by(
        ledger_id=ledger.id, source_type=kind, source_id=order.id).first() is not None)


def _guard_sale_edit(db, order, total_price=None, status=None):
    data = {"order_no": order.order_no}
    if has_invoice(db, order.account_id, EntityType.SALE_ORDER.value, order.id):
        raise BusinessError(code=ErrorCode.ORDER_ITEMS_FOLLOW_INVOICE, data=data)
    if order.source_type != OrderSourceKind.NO_INVOICE:
        raise BusinessError(code=ErrorCode.SALE_SOURCE_UNVERIFIED, data=data)
    if status is not None and status != order.status:
        raise BusinessError(code=ErrorCode.SALE_EDIT_STATUS_CONFLICT, data=data)
    if total_price is not None:
        raise BusinessError(code=ErrorCode.SALE_TOTAL_LOCK_UNSUPPORTED, data=data)
    if _has_returns(db, order):
        raise BusinessError(code=ErrorCode.SALE_EDIT_HAS_RETURNS, data=data)


def sale_edit_options(db, order):
    """预览仅用于表单，写入时仍重新检查当时的关联、期间和税率。"""
    options = {"customer_locked": _customer_locked(db, order),
               "line_lock_reason": None, "requires_tax_rate": None}
    try:
        _guard_sale_edit(db, order)
        if is_period_closed(db, order.account_id, order.sale_date_l1):
            raise BusinessError(code=ErrorCode.PERIOD_CLOSED, data={
                "period": period_label(order.sale_date_l1), "action": "修改销售单明细"})
        account = db.get(models.Account, order.account_id)
        options["requires_tax_rate"] = needs_explicit_sale_rate(db, account, order.sale_date_l1)
    except BusinessError as error:
        if error.code not in (ErrorCode.ORDER_ITEMS_FOLLOW_INVOICE, ErrorCode.SALE_SOURCE_UNVERIFIED,
                              ErrorCode.SALE_EDIT_HAS_RETURNS, ErrorCode.PERIOD_CLOSED,
                              ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED):
            raise
        options["line_lock_reason"] = error.message
    return options


def _prepare_replacement(db, account_id, order, items):
    rows = []
    old_rates = {row.product_id: row.tax_rate_l1 for row in order.items}
    rates = set()
    for item in items:
        if item.get("unit_price_l1") is not None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "无票销售请只填含税成交单价，不能提交不含税单价"})
        if item.get("gross_unit_price_l1") is None:
            raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                                data={"field": "gross_unit_price", "field_label": "无票销售含税成交单价"})
        rows.append(NoInvoiceSaleItem(product_id=item["product_id"], quantity=item["quantity_l1"],
                                      gross_unit_price=item["gross_unit_price_l1"]))
        rate = item.get("tax_rate_l1")
        rates.add(rate if rate is not None else old_rates.get(item["product_id"]))
    if len(rates) > 1 and None not in rates:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "同一张无票销售单请使用同一税率"})
    explicit_rate = None if None in rates else rates.pop()
    return prepare_sale_lines(db, account_id, order.sale_date_l1, rows, explicit_rate)


@writes(models.SaleItem.quantity_l1)
@writes(models.SaleItem.unit_price_l1)
@writes(models.SaleItem.gross_unit_price_l1)
@writes(models.SaleItem.tax_rate_l1)
@writes(models.SaleItem.total_price_l1)
@writes(models.SaleOrder.total_price_l1)
@writes(models.SaleOrder.tax_amount_l1)
def update_sale_items(db, account_id, operator, order_id, items, total_price=None, status=None,
                      cash_handling=OrderCancelCashHandling.REJECT):
    """空列表表示作废；非空列表全量替换未关联发票的无票销售明细。"""
    order = get_sale_order(db, account_id, order_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": order_id})

    if len(items) == 0:
        # 整单作废形态：已发生业务的单据禁止硬删除（唯一性约束口径 4），
        # 走 canonical 取消路径（与 CancelOrder 同一条事件链），冲销统一由
        # sale_order.cancelled 事件驱动；不在此直连 orchestrator reverse——
        # 事件侧还会再冲一次，一次作废会写出两条 sale_order_reversal 反向流水。
        OrderLifecycle.cancel_or_delete_sale_order(
            db=db, account_id=account_id, operator=operator,
            order_id=order_id, delete=False, cash_handling=cash_handling,
        )
        return None

    if status == OrderStatus.CANCELLED and order.status != OrderStatus.CANCELLED:
        ensure_order_cancel_allowed(db, account_id, order, "sale", cash_handling)
    _guard_sale_edit(db, order, total_price, status)
    lines, tax = _prepare_replacement(db, account_id, order, items)
    gross = with_tax_from(sum(line["net_amount"] for line in lines), tax)
    received = received_amount(db, account_id, order.id)
    if gross < received:
        difference = minus(received, gross)
        raise BusinessError(code=ErrorCode.SALE_BELOW_RECEIVED, data={
            "order_no": order.order_no, "gross": str(gross), "received": str(received),
            "difference": str(difference),
        })
    OrderLifecycle.replace_sale_lines(db, order, operator, lines, tax)
    return order


def update_sale_fields(db, account_id, operator, order_id, cash_handling=OrderCancelCashHandling.REJECT, **fields):
    """更新销售单字段 — 提取自 UpdateSaleOrderFieldsHandler"""
    order = get_sale_order(db, account_id, order_id)
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "销售单", "order_id": order_id})

    customer_id = fields.get("customer_id")
    if customer_id is not None and customer_id != order.customer_id and _customer_locked(db, order):
        raise BusinessError(code=ErrorCode.SALE_CUSTOMER_LOCKED, data={"order_no": order.order_no})
    # 审查 H1：字段更新直写 status 会绕过挂起恢复的到期门禁（#83），
    # 与采购侧 update_purchase_fields 同款拦截：转 completed 前业务日期必须已到。
    old_status = order.status
    requested_status = fields.get('status')
    if requested_status == OrderStatus.CANCELLED and old_status != OrderStatus.CANCELLED:
        # 普通改状态与专用取消入口走同一条取消链（库存/凭证冲销 + 收付款口径，BR-6）
        return OrderLifecycle.cancel_or_delete_sale_order(
            db=db, account_id=account_id, operator=operator,
            order_id=order_id, delete=False, cash_handling=cash_handling,
        )
    if requested_status == OrderStatus.COMPLETED and old_status != OrderStatus.COMPLETED:
        from policy.business_date import require_business_date_reached
        require_business_date_reached(order.sale_date_l1)

    requested_payment_status = fields.get('payment_status')
    if requested_payment_status is not None:
        # #179 同类：收款状态只能由累计净收款派生，手工写入会把部分收款伪造成已结清
        # （采购侧同一护栏见 commands/orders/_purchase.py）。
        snap = receivable_snapshot(db, account_id, order.id)
        if snap and requested_payment_status != snap["status"]:
            if snap.get("needs_review"):
                details = (f"销售单存在退货记录但退货金额无法核对（{snap['review_reason']}），"
                           f"收款状态待核，不能手工修改；请先核对退货单、红字发票和库存冲回流水")
            else:
                details = (f"销售单收款状态由累计收款自动计算"
                           f"（当前「{ENUM_LABELS['payment_status'][snap['status']]}」，"
                           f"剩余应收 {snap['remaining']} 元），不能手工修改；请通过收款或冲红收款调整")
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": details,
                      "order_id": order.id, "payment_status": snap["status"],
                      "remaining": str(snap["remaining"]) if snap["remaining"] is not None else None,
                      "needs_review": bool(snap.get("needs_review"))},
                ai_instruction="STOP_RETRYING. 不要手工改收款状态；收款走 create_receipt，"
                               "冲红走 reverse_receipt。",
            )

    field_map = {
        'customer_id': fields.get('customer_id'),
        'payment_status': fields.get('payment_status'),
        'notes': fields.get('notes'),
        'image_url': fields.get('image_url'),
        'status': fields.get('status'),
    }
    for k, v in field_map.items():
        if v is not None:
            setattr(order, k, v)

    emit("sale_order.fields_updated", db=db, account_id=account_id, order=order, operator=operator,
         log_action="update",
         log_detail=f"更新销售单字段 {order.order_no}")
    db.flush()
    return order

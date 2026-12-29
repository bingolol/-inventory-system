"""冲红级联策略 — ReverseInvoice 的级联分支提取为可注册策略

每个策略实现 cascade(db, account_id, operator, invoice, red_invoice, reason) -> list[str]。
resolve_reversal 通过策略注册表分发，新增级联类型无需修改 dispatcher。
"""

from decimal import Decimal
from typing import Any, Callable, Dict, List

import models
from accounting_engine import AccountingEngine
from crud.orders import get_first_purchase_stock_move
from domain.line_tax import resolve_line_tax
from enums import OrderStatus
from finance_integration import find_reversible_original_move, get_existing_ledger_id, require_reversal_move
from services.red_invoice import related_order
from operation_result import EntityType
from utils import to_decimal, Q2
from utils.price import with_tax_from, ROUND_HALF_UP
from errors import BusinessError, ErrorCode
from services.return_allocation import allocate_return
from services.purchase_pool_guard import (
    ensure_purchase_cancel_pool_can_absorb,
    ensure_purchase_return_line_can_absorb,
)
from ._sale import locked_reverse_cost
from services.taxpayer_history import resolve_identity_record

from sqlalchemy import func as sqlfunc


_accounting = AccountingEngine()


CascadeStrategy = Callable[[Any, int, str, Any, Any, str], List[str]]
_reversal_strategies: Dict[str, CascadeStrategy] = {}


def _required_red_amount(red_invoice, field: str) -> Decimal:
    """取无行红票票面金额（绝对值）；字段缺失直接报错，不做推算兜底。"""
    value = getattr(red_invoice, field, None)
    if value is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": f"Invoice.{field}", "invoice_no": red_invoice.invoice_no},
        )
    return abs(to_decimal(value))


def register_cascade_strategy(related_type: str) -> Callable[[CascadeStrategy], CascadeStrategy]:
    """注册冲红级联策略装饰器。

    用法::

        @register_cascade_strategy("sale_order")
        def _cascade_sale(db, account_id, operator, invoice, red_invoice, reason):
            ...
    """
    def decorator(fn: CascadeStrategy) -> CascadeStrategy:
        _reversal_strategies[related_type] = fn
        return fn
    return decorator


def resolve_reversal(db, account_id, operator, invoice, red_invoice, reason) -> List[str]:
    """分发到对应策略 — 替代原 ReverseInvoiceHandler 中的 if-else 树。"""
    related_type = invoice.related_order_type
    related_id = invoice.related_order_id

    if related_type in (EntityType.SALE_ORDER.value, EntityType.PURCHASE_ORDER.value):
        label = "采购单" if related_type == EntityType.PURCHASE_ORDER.value else "销售单"
        order = related_order(db, account_id, invoice)
        if not order:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": label, "order_id": related_id})
        if order.status == OrderStatus.CANCELLED:
            return [f"{label}已取消（凭证库存已冲红，跳过）"]
        if order.status != OrderStatus.COMPLETED:
            raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                                data={"status": f"{label}未入账", "action": "冲红"})
        # 按行退货和部分冲红另记凭证，也必须存在可追溯的原单凭证。
        original = find_reversible_original_move(
            db, get_existing_ledger_id(db, account_id), related_type, order.id, force=True)
        require_reversal_move(original, label, order.id)
        if red_invoice.items:
            from ._red_cascade import cascade_red_lines
            return cascade_red_lines(db, account_id, operator, invoice, red_invoice, order)

    if related_type and related_id and related_type in _reversal_strategies:
        return _reversal_strategies[related_type](
            db, account_id, operator, invoice, red_invoice, reason
        )

    return ["独立发票（无级联冲红）"]


@register_cascade_strategy(EntityType.SALE_ORDER.value)
def _cascade_sale(db, account_id, operator, invoice, red_invoice, reason) -> List[str]:
    """销项发票冲红级联 — 销售凭证冲红 + 库存回退（支持部分退货）

    BR-REV: 必须先级联冲红关联收款，否则收款凭证残留、银行余额不回滚、BS 应收/银行不符。
    """
    from engine_finance import FinanceEngine
    from engine_inventory import InventoryEngine

    lines = []
    sale_order = db.query(models.SaleOrder).filter(
        models.SaleOrder.id == invoice.related_order_id,
        models.SaleOrder.account_id == account_id,
    ).first()

    # ── 级联冲红关联收款 ──
    # project_memory 约束：reverse_invoice must check associated receipts。
    # 若有未冲红收款（直接挂销售单的 + 经销项发票挂进来的），自动级联冲红并逐笔冲红收款凭证。
    if sale_order:
        from services.order_cancel_guard import active_receipts_for_sale
        unreversed_receipts = active_receipts_for_sale(db, account_id, sale_order.id)
        if unreversed_receipts:
            from commands.reversal_ops import reverse_receipts
            reverse_receipts(db, account_id, sale_order.id)
            lines.append(f"级联冲红收款 {len(unreversed_receipts)} 笔")

    if sale_order and sale_order.status == OrderStatus.CANCELLED:
        lines.append("销售单已取消（凭证库存已冲红，跳过）")
        return lines

    if sale_order and sale_order.status == OrderStatus.COMPLETED:
        reversed_qty_map = {}
        reversal_moves = db.query(
            models.StockMove.product_id,
            sqlfunc.sum(models.StockMove.quantity_l1).label('rev_qty')
        ).filter(
            models.StockMove.source_type == "sale_order_reversal",
            models.StockMove.account_id == account_id,
            models.StockMove.ref_source_id == sale_order.id,
        ).group_by(models.StockMove.product_id).all()
        for row in reversal_moves:
            reversed_qty_map[row.product_id] = abs(int(row.rev_qty))

        remaining_items = []
        for item in sale_order.items:
            already_reversed = reversed_qty_map.get(item.product_id, 0)
            remaining_qty = item.quantity_l1 - already_reversed
            if remaining_qty > 0:
                remaining_items.append((item, remaining_qty))

        if not remaining_items:
            require_reversal_move(
                FinanceEngine(db, account_id).reverse_sale(sale_order.id, force=True), "销售单", sale_order.id)
            lines.append("冲红销售凭证（库存已全部退货）")
        else:
            has_partial_return = any(v > 0 for v in reversed_qty_map.values())
            if has_partial_return:
                from finance_integration import post_journal as _pj
                account = db.query(models.Account).filter(models.Account.id == account_id).first()
                taxpayer_type = resolve_identity_record(
                    db, account, red_invoice.booked_date_l1)["taxpayer_type_l3"]
                cost_ret = Decimal("0")
                eng_inv = InventoryEngine(db)
                for item, rem_qty in remaining_items:
                    product = db.query(models.Product).filter(
                        models.Product.id == item.product_id,
                        models.Product.account_id == account_id,
                    ).first()
                    if product and product.track_inventory_l3:
                        move = db.query(models.StockMove).filter(
                            models.StockMove.source_type == EntityType.SALE_ORDER.value,
                            models.StockMove.source_id == sale_order.id,
                            models.StockMove.product_id == item.product_id,
                        ).first()
                        # 校验放在 reverse() 之前，避免报错时已写入反向流水
                        uc = locked_reverse_cost(move, EntityType.SALE_ORDER.value, sale_order.id,
                                                 item.product_id)
                        # 余量全部冲回时须扣除之前已经分摊的成本，不能再用舍入单价反算。
                        allocation = allocate_return(
                            db, account_id=account_id, order_type=EntityType.SALE_ORDER.value,
                            order_id=sale_order.id, product_id=item.product_id,
                            return_type=EntityType.INVOICE.value, return_id=red_invoice.id,
                            return_date=red_invoice.booked_date_l1, quantity=rem_qty,
                            original_quantity=item.quantity_l1, original_cost=move.total_cost_l2,
                            original_tax=Decimal("0"),
                            basis={"source": "red_invoice", "original_move_id": move.id,
                                   "red_invoice_no": red_invoice.invoice_no, "tax_source": "red_invoice"},
                        )
                        eng_inv.reverse(
                            account_id=account_id, product_id=item.product_id,
                            quantity=rem_qty, unit_cost=uc,
                            total_cost_override=allocation.current_cost,
                            source_type=EntityType.SALE_ORDER.value, source_id=sale_order.id,
                            operator=operator, source_id_override=red_invoice.id,
                            cause_source_type=EntityType.INVOICE.value,
                            cause_source_id=red_invoice.id,
                        )
                        cost_ret += allocation.current_cost
                # 冲减金额唯一真相源：无行红票票面三金额。
                # 不能用 SaleItem.total_price_l1 推算——那是行不含税额，不是价税合计；
                # 也不能拿含税订单总额当分摊分母（分子不含税、分母含税会少冲一个税额）。
                total_with_tax_ret = _required_red_amount(red_invoice, "amount_with_tax_l1")
                total_without_tax_ret = _required_red_amount(red_invoice, "amount_without_tax_l1")
                tax_ret = _required_red_amount(red_invoice, "tax_amount_l1")
                # 凭证事实来源是红票本身：source_model=invoice、source_id=红票 id，
                # 按红票查得回 invoices 表（trace 票号反查口径）；move_type 仍是
                # sale_return，走销售退货冲红科目模板，两者是两个字段。
                _pj(db, account_id, EntityType.SALE_RETURN.value, {
                    "partner_id": sale_order.customer_id or 0,
                    "total_with_tax": total_with_tax_ret,
                    "total_without_tax": total_without_tax_ret,
                    "tax_amount": tax_ret,
                    "cost_return": cost_ret.quantize(Q2, rounding=ROUND_HALF_UP),
                    "taxpayer_type": taxpayer_type,
                    "source_model": EntityType.INVOICE.value,
                    "source_id": red_invoice.id,
                    "date": red_invoice.booked_date_l1,
                })
                lines.append(f"冲红剩余销售部分({len(remaining_items)}项，已扣减部分退货)")
            else:
                require_reversal_move(
                    FinanceEngine(db, account_id).reverse_sale(sale_order.id, force=True), "销售单", sale_order.id)
                lines.append("冲红销售凭证")
                eng_inv = InventoryEngine(db)
                for item in sale_order.items:
                    unit_cost = to_decimal(item.unit_cost_l2) if item.unit_cost_l2 else Decimal('0')
                    eng_inv.reverse(
                        account_id=account_id, product_id=item.product_id,
                        quantity=item.quantity_l1, unit_cost=unit_cost,
                        source_type=EntityType.SALE_ORDER.value, source_id=sale_order.id,
                        operator=operator,
                    )
                lines.append(f"库存回退({len(sale_order.items)}项)")
    else:
        lines.append("销售单状态异常，跳过级联冲红")

    return lines


@register_cascade_strategy(EntityType.PURCHASE_ORDER.value)
def _cascade_purchase(db, account_id, operator, invoice, red_invoice, reason) -> List[str]:
    """进项发票冲红级联 — 采购凭证冲红 + 库存退回（支持部分退货，与 _cascade_sale 对称）"""
    from engine_finance import FinanceEngine
    from engine_inventory import InventoryEngine
    from finance_integration import post_journal as _pj
    from services.personal_advance_link import (
        close_purchase_advance,
        ensure_purchase_advance_can_reverse,
        get_linked_purchase_advance,
    )

    lines = []
    purchase_order = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.id == invoice.related_order_id,
        models.PurchaseOrder.account_id == account_id,
    ).first()

    linked_advance = (
        get_linked_purchase_advance(db, account_id, purchase_order.id)
        if purchase_order else None
    )

    if purchase_order and purchase_order.status == OrderStatus.CANCELLED:
        lines.append("采购单已取消（凭证库存已冲红，跳过）")
        return lines

    if purchase_order and purchase_order.status == OrderStatus.COMPLETED:
        # 个人垫付采购（2241 快捷采购 / 2202 收件代付）：有未冲红偿还时先阻止
        if linked_advance and not linked_advance.is_reversed:
            ensure_purchase_advance_can_reverse(db, account_id, purchase_order)
        # 统计已部分退货数量（与 _cascade_sale 对称）
        reversed_qty_map = {}
        reversal_moves = db.query(
            models.StockMove.product_id,
            sqlfunc.sum(models.StockMove.quantity_l1).label('rev_qty')
        ).filter(
            models.StockMove.source_type == "purchase_order_reversal",
            models.StockMove.account_id == account_id,
            models.StockMove.ref_source_id == purchase_order.id,
        ).group_by(models.StockMove.product_id).all()
        for row in reversal_moves:
            reversed_qty_map[row.product_id] = abs(int(row.rev_qty))

        # 计算剩余未退货数量
        remaining_items = []
        for item in purchase_order.items:
            already_reversed = reversed_qty_map.get(item.product_id, 0)
            remaining_qty = item.quantity_l1 - already_reversed
            if remaining_qty > 0:
                remaining_items.append((item, remaining_qty))

        if not remaining_items:
            # 已全部退货：直接冲红采购凭证
            require_reversal_move(
                FinanceEngine(db, account_id).reverse_purchase(purchase_order.id, force=True), "采购单", purchase_order.id)
            close_purchase_advance(db, account_id, purchase_order)
            lines.append("冲红采购凭证（库存已全部退货）")
        else:
            has_partial_return = any(v > 0 for v in reversed_qty_map.values())
            if has_partial_return:
                # 部分退货场景：冲红剩余部分（#87）。凭证字段对齐
                # engine_journal._build_purchase_return 契约；取数与 _red_cascade /
                # _purchase.return_purchase_order 同一口径：成本走 ReturnAllocation
                # 分摊（真相源=原采购流水/票面行金额），税额走票面行税额（口径11
                # 单行/零税额沿用整票税额），抵扣态按原采购日期身份段解析
                # （FinanceEngine.input_vat_deductible），不读账本当前类型。
                if linked_advance and not linked_advance.is_reversed:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": f"采购单 #{purchase_order.id} 存在个人垫付明细 {linked_advance.advance_no}，"
                            f"部分退货的垫付冲减需整单处理：请先冲红偿还记录，再整单冲红采购后重录",
                            "purchase_order_id": purchase_order.id, "advance_id": linked_advance.id},
                        ai_instruction="STOP_RETRYING. 个人垫付采购暂不支持部分退货冲减，请整单冲红后重新录入。",
                    )
                enable_vat = FinanceEngine(db, account_id).input_vat_deductible(purchase_order)
                # 整票税额原样透传：缺值由 resolve_line_tax 按口径11 判定（单行沿用、
                # 多行无票面税额一律拒绝），不在这里替它补 0——补 0 会把"真相源缺值"
                # 伪装成"税额就是 0"，冲红税额静默少冲（AP-7.3 / G-40）。
                header_tax = purchase_order.tax_amount_l1
                line_count = len(purchase_order.items)
                total_cost_ret = Decimal("0")
                total_tax_ret = Decimal("0")
                # 退货池吸收守卫的跨行累计缓存（与整单取消守卫同口径，R2b/B-2）
                available_pool = {}
                eng_inv = InventoryEngine(db)
                for item, rem_qty in remaining_items:
                    orig_qty = to_decimal(item.quantity_l1)
                    if orig_qty <= 0:
                        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "冲红时商品数量为0或负数", "product_id": item.product_id})
                    product = db.query(models.Product).filter(
                        models.Product.id == item.product_id,
                        models.Product.account_id == account_id,
                    ).first()
                    original_move = get_first_purchase_stock_move(
                        db, account_id, purchase_order.id, item.product_id)
                    original_cost = _accounting.purchase_original_line_cost(
                        movement_cost=(original_move.total_cost_l2 if original_move else None),
                        movement_present=original_move is not None,
                        line_net=item.total_price_l1,
                        line_gross=item.amount_with_tax_l1,
                        header_gross=purchase_order.total_price_l1,
                        line_count=line_count,
                        enable_vat_deduction=enable_vat,
                        product_id=item.product_id,
                    )
                    original_tax = Decimal("0")
                    if enable_vat:
                        original_tax = abs(resolve_line_tax(
                            item.tax_amount_l1,
                            line_count=line_count,
                            header_tax=header_tax,
                        ))
                    allocation = allocate_return(
                        db,
                        account_id=account_id,
                        order_type=EntityType.PURCHASE_ORDER.value,
                        order_id=purchase_order.id,
                        product_id=item.product_id,
                        return_type=EntityType.INVOICE.value,
                        return_id=red_invoice.id,
                        return_date=red_invoice.booked_date_l1,
                        quantity=rem_qty,
                        original_quantity=item.quantity_l1,
                        original_cost=original_cost,
                        original_tax=original_tax,
                        basis={"source": "red_invoice_no_lines",
                               "red_invoice_no": red_invoice.invoice_no},
                    )
                    cost = allocation.current_cost
                    tax = allocation.current_tax if enable_vat else Decimal("0")
                    # 冲回前先过池吸收守卫：冲回金额超过剩余库存价值时拒绝（R2b/B-2）
                    ensure_purchase_return_line_can_absorb(
                        db, account_id, purchase_order, item.product_id,
                        cost, available_pool)
                    if product and product.track_inventory_l3:
                        eng_inv.reverse(
                            account_id=account_id, product_id=item.product_id,
                            quantity=rem_qty, unit_cost=to_decimal(item.unit_price_l1),
                            source_type=EntityType.PURCHASE_ORDER.value, source_id=purchase_order.id,
                            operator=operator, source_id_override=red_invoice.id,
                            cause_source_type=EntityType.INVOICE.value, cause_source_id=red_invoice.id,
                            move_date=red_invoice.booked_date_l1, total_cost_override=cost,
                        )
                    total_cost_ret += cost
                    total_tax_ret += tax
                inventory_cost_return = total_cost_ret.quantize(Q2, rounding=ROUND_HALF_UP)
                tax_return = total_tax_ret.quantize(Q2, rounding=ROUND_HALF_UP) if enable_vat else Decimal("0")
                _pj(db, account_id, EntityType.PURCHASE_RETURN.value, {
                    "partner_id": purchase_order.supplier_id or 0,
                    # 恒等式正算（§2.9 豁免）：价税合计 = 实际冲回成本 + 进项税转出，
                    # 与 _purchase / _red_cascade 两条既有采购退货路径一致
                    "total_with_tax": with_tax_from(inventory_cost_return, tax_return),
                    "inventory_cost_return": inventory_cost_return,
                    "tax_return": tax_return,
                    "enable_vat_deduction": enable_vat,
                    "source_model": EntityType.INVOICE.value,
                    "source_id": red_invoice.id,
                    # 凭证落记账期间（booked_date_l1），与销售分支（#181）及
                    # _red_cascade 有行采购分支同一口径；开票日可能是跨月日期
                    "date": red_invoice.booked_date_l1,
                })
                lines.append(f"冲红剩余采购部分({len(remaining_items)}项，已扣减部分退货)")
            else:
                # 无部分退货：全额冲红
                require_reversal_move(
                    FinanceEngine(db, account_id).reverse_purchase(purchase_order.id, force=True), "采购单", purchase_order.id)
                close_purchase_advance(db, account_id, purchase_order)
                lines.append("冲红采购凭证")
                # 全额库存冲回同样过池吸收守卫（金额取数与整单取消守卫同源，
                # R2b/B-2）；先守卫后写流水，任一行穿底即整体拒绝
                ensure_purchase_cancel_pool_can_absorb(db, account_id, purchase_order)
                eng_inv = InventoryEngine(db)
                for item in purchase_order.items:
                    unit_cost = to_decimal(item.unit_price_l1)
                    eng_inv.reverse(
                        account_id=account_id, product_id=item.product_id,
                        quantity=item.quantity_l1, unit_cost=unit_cost,
                        source_type=EntityType.PURCHASE_ORDER.value, source_id=purchase_order.id,
                        operator=operator,
                    )
                lines.append(f"库存退回({len(purchase_order.items)}项)")
    else:
        lines.append("采购单状态异常，跳过级联冲红")

    return lines


@register_cascade_strategy(EntityType.FIXED_ASSET.value)
def _cascade_fixed_asset(db, account_id, operator, invoice, red_invoice, reason) -> List[str]:
    """固定资产发票冲红 — 冲红总账凭证 + 资产卡片标记已冲红"""
    from finance_integration import reverse_fixed_asset_purchase_journal

    lines = []
    asset_id = invoice.related_order_id
    asset = db.query(models.FixedAsset).filter(
        models.FixedAsset.id == asset_id,
        models.FixedAsset.account_id == account_id,
    ).first()
    if asset:
        if asset.status == "已冲红":
            lines.append("资产卡片已冲红，跳过")
        else:
            # 原凭证可能是直接路由（fixed_asset）来源，逐一尝试冲红
            require_reversal_move(
                reverse_fixed_asset_purchase_journal(db, account_id, asset_id, force=True),
                "固定资产", asset_id)
            asset.status = "已冲红"
            lines.append(f"冲红固定资产凭证 + 资产卡片 #{asset_id} 标记已冲红")
    else:
        lines.append(f"资产卡片 #{asset_id} 不存在，跳过")
    return lines


@register_cascade_strategy(EntityType.EXPENSE.value)
def _cascade_expense(db, account_id, operator, invoice, red_invoice, reason) -> List[str]:
    """费用发票冲红 — 冲红费用凭证 + 标记 Expense.is_reversed=True

    BR-REV: 修复前仅日志记录不冲红凭证，留下 dangling AccountMove 导致 BS 不平。
    """
    from finance_integration import reverse_journal
    from datetime import datetime

    lines = []
    expense_id = invoice.related_order_id
    expense = db.query(models.Expense).filter(
        models.Expense.id == expense_id,
        models.Expense.account_id == account_id,
    ).first()
    if expense:
        if expense.is_reversed:
            lines.append(f"费用 #{expense_id} 已冲红，跳过")
        else:
            require_reversal_move(
                reverse_journal(db, account_id, EntityType.EXPENSE.value, expense_id, force=True),
                "费用", expense_id)
            expense.is_reversed = True
            expense.reversed_at = datetime.now()
            lines.append(f"冲红费用凭证 + Expense #{expense_id} 标记已冲红")
    else:
        lines.append(f"费用 #{expense_id} 不存在，跳过")
    return lines

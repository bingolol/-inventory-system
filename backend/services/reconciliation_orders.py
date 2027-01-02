"""Independent order and return checks. Expected facts and actual stock/journal remain separate; purchase return coverage is an explicit output."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from types import MappingProxyType
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, OTHER_PAYABLES
from domain.order_activity import order_activity
from enums import ENUM_LABELS, PaymentMethod, RelatedDocumentKind
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.observation_period import SKIP_KIND_KEY_FACT_MISSING
from utils import to_decimal
from utils.price import MONEY_TOLERANCE
from services.reconciliation_types import SECTION_ORDERS, SECTION_LABELS
from services.reconciliation_format import DIRECTION_OVERSTATED, ITEM_DIFFERENCE, ITEM_PENDING, ORDER_STATUS_LABELS, _ZERO, _difference_item, _fmt_qty, _format_money, _handling, _independent_item, _iso_date, _move_abs_cost, _order_doc, _return_doc, _section_status, _item_summary
from services.reconciliation_evidence import EVIDENCE_MATCHED, EVIDENCE_DIFFERENCE, EVIDENCE_PENDING, EVIDENCE_UNCOVERED, ObjectEvidenceCollector, _source_ref_dicts
from services.reconciliation_facts import ReconciliationFacts, expected_purchase_return_scope
from services.reconciliation_format import ADVANCER_PARTNER_TYPE, _order_lines_view, _partner_label
from services.reconciliation_types import OrdersCheckResult


def check_orders(ctx: ReconciliationFacts) -> OrdersCheckResult:
    evidence = ObjectEvidenceCollector(
        account_id=ctx.account_id, ledger_id=ctx.ledger_id, as_of=ctx.as_of)
    items = []
    skipped = []
    scanned = {
        "sale_orders": len(ctx.sale_orders),
        "purchase_orders": len(ctx.purchase_orders),
        "sale_returns": len(ctx.sale_returns),
        "purchase_returns": len(ctx.purchase_returns),
        "stock_moves": len(ctx.stock_moves),
    }
    has_ledger = ctx.ledger_id is not None

    def check_order(order, *, order_kind: str, order_label: str, route: str,
                    items_rows: list, sign: int, date_value):
        key = (order_kind, order.id)
        order_no = order.order_no
        status = order.status
        active = order_activity(status)
        if key in ctx.cascade_order_keys and active is not None:
            skipped.append({
                "object": f"{order_label} {order_no}",
                "reason": "存在红字发票级联冲红，按红票明细分摊核对不在本次范围",
                "categories": [
                    "sale_quantity", "purchase_quantity", "order_voucher_amount",
                    "inbound_cost", "outbound_cost",
                ],
                "source_ids": [order.id],
            })
            return
        reverse_type = f"{order_kind}_reversal"
        doc = _order_doc(order, kind=order_kind, kind_label=order_label,
                         date_value=date_value,
                         lines=_order_lines_view(items_rows, ctx.products), route=route)
        entry = _handling(order_label, [
            {"label": f"查看{order_label} {order_no}", "route": route},
            {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])

        if active is None:
            reason = "原单状态缺失或非法，无法确定应有出入库及生效凭证，不按完成或未完成猜测"
            items.append(_independent_item(
                section=SECTION_ORDERS, category="order_status_unverified",
                category_label="原单状态", root_cause="order_status_unverified",
                root_cause_label=reason, ledger=ctx.ledger_view,
                earliest_date=_iso_date(date_value), source_document=doc,
                related_transactions=[], related_vouchers=[],
                expected_value=None, actual_value=order.status,
                actual_display="待核", difference_amount=None, direction=None,
                basis=reason, handling_entry=entry, status=ITEM_PENDING,
            ))
            categories = [
                "purchase_quantity" if sign > 0 else "sale_quantity",
                "order_voucher_amount", "order_voucher_partner",
                "inbound_cost" if sign > 0 else "outbound_cost",
                "purchase_order_payment_status" if sign > 0 else "sale_order_payment_status",
            ]
            skipped.append({
                "object": f"{order_label} {order_no}", "reason": reason,
                "kind": SKIP_KIND_KEY_FACT_MISSING,
                "categories": categories, "source_kinds": [order_kind],
                "source_ids": [order.id],
            })
            for category in ("order_status_unverified", "order_voucher_amount", "order_voucher_partner"):
                evidence.record(
                    section=SECTION_ORDERS, category=category, source_document=doc,
                    outcome=EVIDENCE_PENDING, source_refs=_source_ref_dicts([key]),
                    reason=reason, scope="原单状态与有效凭证",
                )
            return

        expected_qty = defaultdict(lambda: _ZERO)
        for row in items_rows:
            product = ctx.products.get(row.product_id)
            if product is None:
                skipped.append({
                    "object": f"{order_label} {order_no} 商品 #{row.product_id}",
                    "reason": "商品档案缺失，跳过出入库数量核对",
                    "kind": SKIP_KIND_KEY_FACT_MISSING,
                    "categories": ["purchase_quantity" if sign > 0 else "sale_quantity"],
                    "source_ids": [order.id],
                })
                continue
            if not product.track_inventory_l3:
                skipped.append({
                    "object": f"{order_label} {order_no} 商品 {product.name}",
                    "reason": "非库存商品，无出入库流水可核",
                })
                continue
            expected_qty[row.product_id] += (to_decimal(row.quantity_l1) * sign) if active else _ZERO

        actual_qty = defaultdict(lambda: _ZERO)
        actual_moves_by_product = defaultdict(list)
        for move in ctx.stock_moves:
            is_base = (
                (move.source_type == order_kind and move.source_id == order.id)
                or (move.source_type == reverse_type and move.source_id == order.id
                    and move.cause_source_type is None)
            )
            if not is_base:
                continue
            actual_qty[move.product_id] += to_decimal(move.quantity_l1)
            actual_moves_by_product[move.product_id].append(move)

        product_ids = sorted(set(expected_qty) | set(actual_qty))
        for product_id in product_ids:
            product = ctx.products.get(product_id)
            expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
            actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
            if expected == actual:
                continue
            higher_is_overstated = sign > 0
            moves = actual_moves_by_product.get(product_id, [])
            related = [
                {
                    "kind": RelatedDocumentKind.STOCK_MOVE,
                    "id": move.id,
                    "date": _iso_date(move.move_date_l1),
                    "quantity": _fmt_qty(move.quantity_l1),
                    "source_type": move.source_type,
                    "source_id": move.source_id,
                    "cause_source_type": move.cause_source_type,
                    "cause_source_id": move.cause_source_id,
                }
                for move in moves
            ]
            item = _difference_item(
                kind="qty",
                expected=expected,
                actual=actual,
                higher_is_overstated=higher_is_overstated,
                section=SECTION_ORDERS,
                category="purchase_quantity" if sign > 0 else "sale_quantity",
                category_label="采购入库数量" if sign > 0 else "销售出库数量",
                root_cause="order_quantity_mismatch",
                root_cause_label=(
                    "按采购原单明细与有效退货记录推导的净入库数量，与出入库流水不一致"
                    if sign > 0 else
                    "按销售原单明细与有效退货记录推导的净出库数量，与出入库流水不一致"
                ),
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(date_value),
                source_document=doc,
                related_transactions=related,
                related_vouchers=ctx.voucher_views(ctx.effective_originals(order_kind, order.id)),
                basis=(
                    f"依据{order_label} {order_no} 明细逐行汇总应有数量"
                    f"（状态：{ORDER_STATUS_LABELS.get(status, status)}），"
                    "与来源指向该单的出入库流水逐商品比较；不跨单抵消"
                ),
                handling_entry=entry,
                key_suffix=f"product:{product_id}",
                notes=[
                    f"原单：{order_label} {order_no}（ID {order.id}）",
                    f"商品：{product.name if product else '#' + str(product_id)}",
                ],
            )
            if item is not None:
                items.append(item)

        # 单笔凭证金额：结算侧科目（销售看应收借方，采购看应付贷方）与源单价税合计
        if has_ledger:
            expected_amount = to_decimal(order.total_price_l1) if active else _ZERO
            expected_partner_type = None
            expected_partner_id = None
            if order_kind == EntityType.SALE_ORDER.value:
                side_label = "应收借方"
                code = ACCOUNTS_RECEIVABLE
                actual_value = ctx.effective_settlement(order_kind, order.id, code, "debit")
            else:
                # 付款方式决定结算侧科目与往来对象：个人垫付记 2241 其他应付款（往来对象为
                # 垫付人），公司付款记 2202 应付账款（往来对象为供应商）（#491 / BR-24）。
                if order.payment_method == PaymentMethod.PRIVATE_ADVANCE:
                    side_label = "其他应付款贷方"
                    code = OTHER_PAYABLES
                    expected_partner_type = ADVANCER_PARTNER_TYPE
                else:
                    side_label = "应付贷方"
                    code = ACCOUNTS_PAYABLE
                    expected_partner_type = EntityType.SUPPLIER.value
                    expected_partner_id = order.supplier_id
                actual_value = ctx.effective_settlement(order_kind, order.id, code, "credit")
            voucher_item = _difference_item(
                kind="money",
                expected=expected_amount,
                actual=actual_value,
                higher_is_overstated=True,
                section=SECTION_ORDERS,
                category="order_voucher_amount",
                category_label="单据生效凭证金额",
                root_cause="order_voucher_amount_mismatch",
                root_cause_label=(
                    f"按{order_label}价税合计与状态推导的生效凭证金额，"
                    f"与按来源生效的分录（{side_label}）不一致"
                ),
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(date_value),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(ctx.originals_by_source.get((order_kind, order.id), [])),
                basis=(
                    f"依据{order_label} {order_no} 价税合计 {_format_money(order.total_price_l1)} 元与状态"
                    f"（{ORDER_STATUS_LABELS.get(status, status)}）推导应生效金额，"
                    f"与该单已过账且未被冲红的分录（科目 {code} {side_label}）比较"
                ),
                handling_entry=entry,
            )
            if voucher_item is not None:
                items.append(voucher_item)
            if expected_partner_type is not None:
                lines = ctx.effective_settlement_lines(order_kind, order.id, code, "credit")
                wrong_partner = [
                    line for line in lines
                    if line.partner_type != expected_partner_type
                    or (expected_partner_id is not None and line.partner_id != expected_partner_id)
                ]
                misplaced = sum((to_decimal(line.credit_l2) for line in wrong_partner), _ZERO)
                if wrong_partner:
                    outcome, reason = EVIDENCE_DIFFERENCE, "采购凭证的结算往来对象与原单不一致"
                elif (actual_value != expected_amount or
                      (active and expected_partner_type == EntityType.SUPPLIER.value
                       and expected_partner_id is None)):
                    outcome, reason = EVIDENCE_UNCOVERED, "有效金额或供应商依据不足以确认往来对象"
                else:
                    outcome, reason = EVIDENCE_MATCHED, "采购结算侧有效金额与往来对象均符合原单及状态"
                evidence.record(
                    section=SECTION_ORDERS, category="order_voucher_partner", source_document=doc,
                    outcome=outcome, expected=expected_amount,
                    actual=actual_value - misplaced if actual_value is not None else None,
                    source_refs=_source_ref_dicts([key, (expected_partner_type, expected_partner_id)]),
                    reason=reason, scope="逐单核对公司采购的供应商编号或个人垫付的往来类型及生效金额",
                )
                if wrong_partner:
                    expected_partner = _partner_label(expected_partner_type, expected_partner_id)
                    actual_partners = "、".join(sorted({
                        _partner_label(line.partner_type, line.partner_id)
                        for line in wrong_partner
                    }))
                    items.append(_independent_item(
                        status=ITEM_DIFFERENCE,
                        section=SECTION_ORDERS,
                        category="order_voucher_partner",
                        category_label="单据生效凭证往来对象",
                        root_cause="order_voucher_partner_mismatch",
                        root_cause_label=(
                            f"按{order_label}原单及付款方式确定的结算往来对象，"
                            "与生效凭证分录挂的往来对象不一致"
                        ),
                        ledger=ctx.ledger_view,
                        earliest_date=_iso_date(date_value),
                        source_document=doc,
                        related_transactions=[],
                        related_vouchers=ctx.voucher_views(
                            ctx.effective_originals(order_kind, order.id)),
                        expected_value=expected_partner,
                        actual_value=actual_partners,
                        difference_amount=_format_money(misplaced),
                        direction=None,
                        basis=(
                            f"依据{order_label} {order_no} 付款方式"
                            f"（{ENUM_LABELS['payment_method'].get(order.payment_method, order.payment_method)}）"
                            f"推导结算往来对象为{expected_partner}，"
                            f"与该单已过账且未被冲红的分录（科目 {code} {side_label}）"
                            f"所挂往来对象比较：实际为{actual_partners}"
                        ),
                        handling_entry=entry,
                    ))

    for order in ctx.sale_orders:
        check_order(
            order, order_kind=EntityType.SALE_ORDER.value, order_label="销售单",
            route=f"/sales-customers?order_id={order.id}",
            items_rows=ctx.sale_items.get(order.id, []), sign=-1,
            date_value=order.sale_date_l1,
        )
    for order in ctx.purchase_orders:
        check_order(
            order, order_kind=EntityType.PURCHASE_ORDER.value, order_label="采购单",
            route=f"/supply-chain?order_id={order.id}",
            items_rows=ctx.purchase_items.get(order.id, []), sign=1,
            date_value=order.purchase_date_l1,
        )

    _check_sale_returns(ctx, evidence, items, skipped)
    purchase_return_coverage = _check_purchase_returns(ctx, evidence, items, skipped)

    section = {
        "key": SECTION_ORDERS,
        "label": SECTION_LABELS[SECTION_ORDERS],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "coverage": {
            "scanned": scanned,
            "skipped": skipped,
            "checked_categories": (
                [
                    "order_status_unverified", "purchase_quantity", "sale_quantity", "order_voucher_amount",
                    "order_voucher_partner", "sale_return_quantity",
                    "return_allocation_missing", "sale_return_cost",
                    "return_voucher_amount", "return_exceeds_order",
                    "return_exceeds_order_amount", "purchase_return_quantity",
                    "purchase_return_cost", "return_voucher_partner",
                ] if has_ledger else [
                    "order_status_unverified", "purchase_quantity", "sale_quantity", "sale_return_quantity",
                    "return_allocation_missing", "sale_return_cost",
                    "purchase_return_quantity", "purchase_return_cost",
                ]
            ),
            "note": "从原单明细与有效退货记录推导应有净量与金额，再比出入库流水与按来源生效的分录。",
        },
    }
    return OrdersCheckResult(
        section=section,
        purchase_return_coverage=MappingProxyType(purchase_return_coverage),
        object_evidence=evidence.rows,
    )

def _check_sale_returns(ctx: ReconciliationFacts, evidence: ObjectEvidenceCollector, items: list, skipped: list) -> None:
    sale_reverse = f"{EntityType.SALE_ORDER.value}_reversal"
    sale_return_orders = {o.id: o for o in ctx.sale_orders}
    original_qty = defaultdict(lambda: _ZERO)
    original_amount = defaultdict(lambda: _ZERO)
    for order_id, rows in ctx.sale_items.items():
        for row in rows:
            original_qty[(order_id, row.product_id)] += to_decimal(row.quantity_l1)
            original_amount[(order_id, row.product_id)] += to_decimal(row.total_price_l1)

    returned_qty = defaultdict(lambda: _ZERO)
    returned_amount = defaultdict(lambda: _ZERO)
    for ret in ctx.sale_returns:
        if ret.status != "posted":
            skipped.append({"object": f"销售退货单 {ret.return_no}", "reason": "退货单未过账，不计入有效退货"})
            continue
        rows = ctx.sale_return_items.get(ret.id, [])
        allocations = {
            a.product_id: a for a in ctx.allocations_by_return.get((EntityType.SALE_RETURN.value, ret.id), [])
        }
        doc = _return_doc(
            ret, kind=EntityType.SALE_RETURN.value, kind_label="销售退货单",
            date_value=ret.return_date_l1,
            lines=[
                {
                    "product_id": row.product_id,
                    "product_name": ctx.products[row.product_id].name if row.product_id in ctx.products else None,
                    "quantity": _fmt_qty(row.quantity_l1),
                    "total_price": _format_money(row.total_price_l1),
                }
                for row in rows
            ],
            route="/sales-customers",
        )
        entry = _handling("销售退货单", [
            {"label": f"查看销售退货单 {ret.return_no}", "route": "/sales-customers"},
            {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        expected_qty = defaultdict(lambda: _ZERO)
        for row in rows:
            expected_qty[row.product_id] += to_decimal(row.quantity_l1)
            returned_qty[(ret.original_order_id, row.product_id)] += to_decimal(row.quantity_l1)
            returned_amount[(ret.original_order_id, row.product_id)] += to_decimal(row.total_price_l1)

        actual_qty = defaultdict(lambda: _ZERO)
        actual_cost = defaultdict(lambda: _ZERO)
        for move in ctx.stock_moves:
            if (move.source_type == sale_reverse
                    and move.cause_source_type == EntityType.SALE_RETURN.value
                    and move.cause_source_id == ret.id):
                actual_qty[move.product_id] += to_decimal(move.quantity_l1)
                actual_cost[move.product_id] += _move_abs_cost(move)

        for product_id in sorted(set(expected_qty) | set(actual_qty)):
            expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
            actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
            product = ctx.products.get(product_id)
            item = _difference_item(
                kind="qty", expected=expected, actual=actual, higher_is_overstated=True,
                section=SECTION_ORDERS,
                category="sale_return_quantity",
                category_label="销售退货入库数量",
                root_cause="sale_return_quantity_mismatch",
                root_cause_label="按销售退货单明细推导的退货入库数量，与出入库流水不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(ret.return_date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.effective_originals(EntityType.SALE_RETURN.value, ret.id)),
                basis=f"依据销售退货单 {ret.return_no} 明细数量，与起因指向该退货单的入库流水比较",
                handling_entry=entry,
                key_suffix=f"product:{product_id}",
                notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
            )
            if item is not None:
                items.append(item)

            allocation = allocations.get(product_id)
            if allocation is None:
                items.append(_independent_item(
                    section=SECTION_ORDERS,
                    category="return_allocation_missing",
                    category_label="退货分摊依据缺失",
                    root_cause="return_allocation_missing",
                    root_cause_label="退货单明细存在但未找到对应分摊记录，成本与累计退货无法独立核对",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(ret.return_date_l1),
                    source_document=doc,
                    related_transactions=[],
                    related_vouchers=[],
                    expected_value=None,
                    actual_value=None,
                    actual_display="未找到",
                    missing_actual=True,
                    difference_amount=None,
                    direction=None,
                    basis="退货分摊记录是退货成本与累计数量的独立依据",
                    handling_entry=entry,
                    key_suffix=f"product:{product_id}",
                    status=ITEM_PENDING,
                    notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
                ))
            else:
                expected_cost = to_decimal(allocation.current_cost)
                actual_cost_value = actual_cost[product_id] if product_id in actual_cost else _ZERO
                cost_item = _difference_item(
                    kind="money", expected=expected_cost, actual=actual_cost_value,
                    higher_is_overstated=True,
                    section=SECTION_ORDERS,
                    category="sale_return_cost",
                    category_label="销售退货成本",
                    root_cause="sale_return_cost_mismatch",
                    root_cause_label="按退货分摊记录推导的退货成本，与入库流水成本不一致",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(ret.return_date_l1),
                    source_document=doc,
                    related_transactions=[],
                    related_vouchers=[],
                    basis="依据退货分摊记录 current_cost，与起因指向该退货单的入库流水成本比较",
                    handling_entry=entry,
                    key_suffix=f"product:{product_id}",
                    notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
                )
                if cost_item is not None:
                    items.append(cost_item)

        # 退货单凭证金额（应收贷方）
        if ctx.ledger_id is not None:
            expected_amount = to_decimal(ret.total_with_tax_l1)
            actual_value = ctx.effective_settlement(
                EntityType.SALE_RETURN.value, ret.id, ACCOUNTS_RECEIVABLE, "credit")
            voucher_item = _difference_item(
                kind="money", expected=expected_amount,
                actual=actual_value,
                higher_is_overstated=True,
                section=SECTION_ORDERS,
                category="return_voucher_amount",
                category_label="退货单生效凭证金额",
                root_cause="sale_return_voucher_mismatch",
                root_cause_label="按销售退货单价税合计推导的生效凭证金额，与应收贷方分录不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(ret.return_date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(ctx.originals_by_source.get(
                    (EntityType.SALE_RETURN.value, ret.id), [])),
                basis=f"依据销售退货单 {ret.return_no} 价税合计 {_format_money(expected_amount)} 元，与应收贷方分录比较",
                handling_entry=entry,
            )
            if voucher_item is not None:
                items.append(voucher_item)
            effective=ctx.effective_originals(EntityType.SALE_RETURN.value,ret.id)
            source_order=sale_return_orders.get(ret.original_order_id)
            valid=(source_order is not None and source_order.account_id==ctx.account_id
                   and _iso_date(source_order.sale_date_l1)<=doc['date'] and len(effective)==1
                   and (ret.move_id is None or effective[0].id==ret.move_id))
            outcome=(EVIDENCE_DIFFERENCE if voucher_item is not None else
                     EVIDENCE_MATCHED if valid and actual_value==expected_amount else EVIDENCE_UNCOVERED)
            evidence.record(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
                outcome=outcome,expected=expected_amount,actual=actual_value,source_refs=_source_ref_dicts([
                    (EntityType.SALE_RETURN.value,ret.id),(EntityType.SALE_ORDER.value,ret.original_order_id)]),
                reason='实际原销售退货单的金额和生效应收贷方逐笔核对；未证明原来源时不销案',
                scope='销售退货同账原单、实际退货单价税合计与其有效应收贷方凭证分别取数')

        # 累计退货不超过原单行：逐行累计，分批不互相抵消
        order = sale_return_orders.get(ret.original_order_id)
        if order is not None:
            for row in rows:
                key = (order.id, row.product_id)
                cum_qty = returned_qty[key]
                orig_qty = original_qty[key] if key in original_qty else _ZERO
                if cum_qty > orig_qty:
                    product = ctx.products.get(row.product_id)
                    items.append(_independent_item(
                        status=ITEM_DIFFERENCE,
                        section=SECTION_ORDERS,
                        category="return_exceeds_order",
                        category_label="累计退货数量超过原单",
                        root_cause="return_exceeds_order_quantity",
                        root_cause_label="多批退货累计数量超过原销售单行数量",
                        ledger=ctx.ledger_view,
                        earliest_date=_iso_date(ret.return_date_l1),
                        source_document=doc,
                        related_transactions=[],
                        related_vouchers=[],
                        expected_value=_fmt_qty(orig_qty),
                        actual_value=_fmt_qty(cum_qty),
                        difference_amount=_fmt_qty(cum_qty - orig_qty),
                        direction=DIRECTION_OVERSTATED,
                        basis=f"依据销售单 {order.order_no} 原行数量与各批有效退货单累计比较",
                        handling_entry=entry,
                        key_suffix=f"product:{row.product_id}",
                        notes=[f"商品：{product.name if product else '#' + str(row.product_id)}"],
                    ))
                cum_amount = returned_amount[key]
                orig_amount = original_amount[key] if key in original_amount else _ZERO
                if cum_amount > orig_amount + MONEY_TOLERANCE:
                    product = ctx.products.get(row.product_id)
                    items.append(_independent_item(
                        status=ITEM_DIFFERENCE,
                        section=SECTION_ORDERS,
                        category="return_exceeds_order_amount",
                        category_label="累计退货金额超过原单",
                        root_cause="return_exceeds_order_amount",
                        root_cause_label="多批退货累计不含税金额超过原销售单行金额",
                        ledger=ctx.ledger_view,
                        earliest_date=_iso_date(ret.return_date_l1),
                        source_document=doc,
                        related_transactions=[],
                        related_vouchers=[],
                        expected_value=_format_money(orig_amount),
                        actual_value=_format_money(cum_amount),
                        difference_amount=_format_money(cum_amount - orig_amount),
                        direction=DIRECTION_OVERSTATED,
                        basis=f"依据销售单 {order.order_no} 原行不含税金额与各批有效退货累计比较",
                        handling_entry=entry,
                        key_suffix=f"product:{row.product_id}",
                        notes=[f"商品：{product.name if product else '#' + str(row.product_id)}"],
                    ))

def _purchase_return_voucher_check(ctx: ReconciliationFacts, evidence: ObjectEvidenceCollector, ret, allocations, order_map, doc, entry, items, skipped) -> str:
    """Return source identity is shared; independent return facts and actual GL are compared separately."""
    code,order=expected_purchase_return_scope(ctx.account_id,ret,order_map)
    expected=to_decimal(ret.total_with_tax_l1)
    key=(EntityType.PURCHASE_RETURN.value,ret.id)
    sources=[key,(EntityType.PURCHASE_ORDER.value,ret.original_order_id)]
    moves=ctx.effective_originals(*key)
    original_moves=ctx.originals_by_source.get(key,[])
    related=ctx.voucher_views(original_moves)
    basis_scope='按实际退货日的同账原采购确认责任科目与往来；退货单价税合计及本次分摊，与生效分录分别取数，不按不同原单或科目总额相抵'
    authority=None
    reason=None
    if order is not None and code is not None:
        from services.purchase_original_source import resolve_original_purchase_accounts
        try:
            authority=resolve_original_purchase_accounts(ctx.db,ctx.account_id,order.id,
                as_of=date.fromisoformat(_iso_date(ret.return_date_l1)))[:3]
            if authority[0]!=code:
                reason='原采购已过账责任科目与原业务付款方式不一致'
                authority=None
        except BusinessError as exc:
            if exc.code!=ErrorCode.TRUTH_SOURCE_FIELD_MISSING:
                raise
            reason=exc.data.get('details','原采购权威账务来源未核实')
    else:
        reason='缺少明确同账原采购及实际付款方式，不能用2202或2241默认填补'

    # Existing independent document value is compared to the proper liability
    # side, even when the originating voucher cannot be fully verified. Such a
    # numerical equality is never a positive historical clearance result.
    if code is not None:
        actual=ctx.effective_settlement(*key,code,'debit')
    elif original_moves:
        # An unknown payable type cannot be declared matched by adding both
        # possible accounts; if even their actual sum differs, keep that known
        # amount difference visible, otherwise mark only uncovered.
        actual=(ctx.effective_settlement(*key,ACCOUNTS_PAYABLE,'debit') or _ZERO)+(ctx.effective_settlement(*key,OTHER_PAYABLES,'debit') or _ZERO)
    else:
        actual=None
    common=dict(section=SECTION_ORDERS,category='return_voucher_amount',category_label='退货单生效凭证金额',
        root_cause='purchase_return_voucher_mismatch',root_cause_label='采购退货事实与原责任科目的生效分录不一致',
        ledger=ctx.ledger_view,earliest_date=doc['date'],source_document=doc,related_transactions=[],
        related_vouchers=related,handling_entry=entry)
    item=_difference_item(kind='money',expected=expected,actual=actual,higher_is_overstated=True,
        basis=f"退货单 {ret.return_no} 价税合计 {_format_money(expected)} 元，与{'科目'+code if code else '两种候选责任科目的已知借方合计（未确定归属）'}比较",**common)
    if item is not None:items.append(item)
    conflict=item is not None
    other_amount=None
    if code is not None:
        other=OTHER_PAYABLES if code==ACCOUNTS_PAYABLE else ACCOUNTS_PAYABLE
        other_lines=ctx.effective_settlement_lines(*key,other,'debit')
        other_amount=sum((abs(to_decimal(line.debit_l2)) for line in other_lines),_ZERO) if moves else None
        if other_amount:
            conflict=True
            items.append(_independent_item(status=ITEM_DIFFERENCE, **common,key_suffix='unexpected_liability',
                expected_value='0.00',actual_value=_format_money(other_amount),difference_amount=_format_money(other_amount),
                direction=None,basis=f"原责任科目为{code}，另有不应出现的{other}退货借方；不同科目不可相抵。"))
    evidence.record(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
        key_suffix='unexpected_liability',outcome=(EVIDENCE_DIFFERENCE if other_amount else
            EVIDENCE_MATCHED if authority is not None and other_amount==_ZERO else EVIDENCE_UNCOVERED),
        expected=_ZERO if code is not None else None,actual=other_amount,
        source_refs=_source_ref_dicts(sources),reason='只核实际原责任之外的借方，不借另一科目抵消',scope=basis_scope+'；非原责任科目应为零')

    # The immutable allocation rows are independent of the observed stock/GL
    # entries. Their gross total must agree with the return's own L1 amount;
    # this does not certify the allocator's original arithmetic.
    allocation_complete=bool(allocations) and all(a.order_id==ret.original_order_id
        and a.order_type==EntityType.PURCHASE_ORDER.value and _iso_date(a.return_date)==doc['date'] for a in allocations)
    gross=None
    allocated=None
    if allocation_complete:
        gross=sum((to_decimal(a.current_cost)+to_decimal(a.current_tax) for a in allocations),_ZERO)
        allocated=_difference_item(kind='money',expected=expected,actual=gross,higher_is_overstated=True,
            key_suffix='allocation_gross',basis='退货单价税合计对本次有效独立分摊 current_cost + current_tax；不使用执行凭证金额作为应有数。',**common)
        if allocated is not None:
            items.append(allocated);conflict=True
    else:
        reason=reason or '退货单缺少完整同原单、同实际日期的分摊事实'
    evidence.record(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
        key_suffix='allocation_gross',outcome=(EVIDENCE_DIFFERENCE if allocated is not None else
            EVIDENCE_MATCHED if gross==expected else EVIDENCE_UNCOVERED),expected=expected,actual=gross,
        source_refs=_source_ref_dicts(sources),reason='只比较明确本次分摊与退货单真实合计，不使用执行凭证金额',scope=basis_scope+'；分摊价税合计')
    link_conflict=False
    if len(moves)!=1 or (ret.move_id is not None and moves and moves[0].id!=ret.move_id):
        if ret.move_id is not None and moves and (len(moves)!=1 or moves[0].id!=ret.move_id):
            conflict=True;link_conflict=True
            items.append(_independent_item(status=ITEM_DIFFERENCE, **common,key_suffix='voucher_source_link',
                expected_value=f'原退货单凭证 #{ret.move_id}',actual_value='、'.join(f'凭证 #{m.id}' for m in moves),
                difference_amount=None,direction=None,basis='退货单明确凭证ID必须对应同一退货来源，不以相等金额替换原凭证。'))
        reason=reason or '退货单缺少唯一、有效且明确关联的实际凭证依据'
    evidence.record(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
        key_suffix='voucher_source_link',outcome=(EVIDENCE_DIFFERENCE if link_conflict else
            EVIDENCE_MATCHED if ret.move_id is not None and len(moves)==1 and moves[0].id==ret.move_id else EVIDENCE_UNCOVERED),
        expected=f'凭证 #{ret.move_id}' if ret.move_id is not None else None,
        actual='、'.join(f'凭证 #{move.id}' for move in moves) if moves else None,
        source_refs=_source_ref_dicts(sources),reason='明确原凭证ID与真实生效来源相符才核清',scope=basis_scope+'；明确原凭证引用')

    # Distinguish an amount/role proof from a counterparty-identity proof.
    # Older legitimate advances may only carry a text name/partner type;
    # absence of a stable ID is uncovered, not an invented conflict or a new
    # mandatory approval requirement for a numerically verified return.
    partner_reason=None
    partner_conflict=False
    expected_party=actual_party=None
    supplier_conflict=order is not None and order.supplier_id is not None and ret.supplier_id!=order.supplier_id
    if supplier_conflict:
        partner_conflict=True
        items.append(_independent_item(status=ITEM_DIFFERENCE, section=SECTION_ORDERS,category='return_voucher_partner',
            category_label='采购退货原往来对象',root_cause='purchase_return_original_supplier_mismatch',
            root_cause_label='退货单明确供应商与其原采购单不一致',ledger=ctx.ledger_view,earliest_date=doc['date'],
            source_document=doc,related_transactions=[],related_vouchers=related,
            expected_value=_partner_label(EntityType.SUPPLIER.value,order.supplier_id),actual_value=_partner_label(EntityType.SUPPLIER.value,ret.supplier_id),
            difference_amount=None,direction=None,basis='按实际同账原采购的供应商ID核对退货单，不按名称相近或金额相等替换。',handling_entry=entry,
            key_suffix='original_supplier'))
    evidence.record(section=SECTION_ORDERS,category='return_voucher_partner',source_document=doc,
        key_suffix='original_supplier',outcome=(EVIDENCE_DIFFERENCE if supplier_conflict else
            EVIDENCE_MATCHED if order is not None and order.supplier_id is not None and ret.supplier_id==order.supplier_id else EVIDENCE_UNCOVERED),
        expected=_partner_label(EntityType.SUPPLIER.value,order.supplier_id) if order is not None and order.supplier_id is not None else None,
        actual=_partner_label(EntityType.SUPPLIER.value,ret.supplier_id) if ret.supplier_id is not None else None,
        source_refs=_source_ref_dicts(sources),reason='明确原采购供应商编号与实际退货单记录相符才核清',
        scope=basis_scope+'；原采购单供应商')
    if authority is not None:
        _,partner_id,partner_type=authority
        party=(partner_type,partner_id)
        lines=ctx.effective_settlement_lines(*key,code,'debit')
        wrong=[line for line in lines if line.partner_type!=partner_type or
                   (partner_id not in (None,0) and line.partner_id!=partner_id)]
        misplaced=sum((abs(to_decimal(line.debit_l2)) for line in wrong),_ZERO)
        expected_party=_partner_label(*party)
        actual_party='、'.join(sorted({_partner_label(line.partner_type,line.partner_id) for line in lines})) if lines else None
        if wrong:
            partner_conflict=True
            items.append(_independent_item(status=ITEM_DIFFERENCE, section=SECTION_ORDERS,category='return_voucher_partner',
                category_label='采购退货原往来对象',root_cause='purchase_return_voucher_partner_mismatch',
                root_cause_label='实际退货责任往来不是原采购凭证的明确往来',
                ledger=ctx.ledger_view,earliest_date=doc['date'],source_document=doc,related_transactions=[],related_vouchers=related,
                expected_value=expected_party,actual_value=actual_party,
                difference_amount=_format_money(misplaced),direction=None,basis='采用退货实际日同账原凭证的真实责任科目与往来对象，逐行与退货生效分录比较。',
                handling_entry=entry))
        if partner_id not in (None,0):
            sources.append(party)
        else:
            partner_reason='原采购责任往来仅有类型、无真实对象编号；不能凭名称作权威核清'
        if not lines or actual!=expected:
            partner_reason=partner_reason or '实际责任科目金额或分录未全部相符，不代替往来核对'
    else:
        partner_reason='实际退货日的原采购责任往来未核实'
    if reason and not conflict:
        skipped.append({'object':f'采购退货单 {ret.return_no} 生效凭证来源','reason':reason,
            # Raw scope absent is essential. An otherwise proven amount with
            # a legacy provenance gap does not become a new amount mismatch.
            **({'kind':SKIP_KIND_KEY_FACT_MISSING} if code is None else {}),
            'categories':['return_voucher_amount'],'source_ids':[ret.id]})
    if partner_reason and not partner_conflict:
        skipped.append({'object':f'采购退货单 {ret.return_no} 往来身份','reason':partner_reason,
                        'categories':['return_voucher_partner'],'source_ids':[ret.id]})
    outcome=EVIDENCE_DIFFERENCE if conflict else (EVIDENCE_MATCHED if reason is None and actual==expected else EVIDENCE_UNCOVERED)
    evidence.record(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
        outcome=outcome,expected=expected,actual=actual,source_refs=_source_ref_dicts(sources),
        reason='同原单责任科目、退货金额及有效凭证依据相符' if outcome==EVIDENCE_MATCHED else (reason or '退货账务金额、科目或原件未全部相符'),
        scope=basis_scope)
    partner_outcome=EVIDENCE_DIFFERENCE if partner_conflict else (EVIDENCE_MATCHED if partner_reason is None and outcome==EVIDENCE_MATCHED else EVIDENCE_UNCOVERED)
    evidence.record(section=SECTION_ORDERS,category='return_voucher_partner',source_document=doc,
        outcome=partner_outcome,expected=expected_party,actual=actual_party,source_refs=_source_ref_dicts(sources),
        reason='同原单真实往来与实际退货分录一致' if partner_outcome==EVIDENCE_MATCHED else (partner_reason or '原退货往来或金额依据存在差异'),
        scope=basis_scope)
    return outcome

def _check_purchase_returns(ctx: ReconciliationFacts, evidence: ObjectEvidenceCollector, items: list, skipped: list) -> dict[int, str]:
    coverage: dict[int, str] = {}
    purchase_reverse = f"{EntityType.PURCHASE_ORDER.value}_reversal"
    original_qty = defaultdict(lambda: _ZERO)
    for order_id, rows in ctx.purchase_items.items():
        for row in rows:
            original_qty[(order_id, row.product_id)] += to_decimal(row.quantity_l1)
    returned_qty = defaultdict(lambda: _ZERO)
    order_map={order.id:order for order in ctx.purchase_orders}
    for ret in ctx.purchase_returns:
        if ret.status != "posted":
            skipped.append({"object": f"采购退货单 {ret.return_no}", "reason": "退货单未过账，不计入有效退货"})
            continue
        allocations = ctx.allocations_by_return.get((EntityType.PURCHASE_RETURN.value, ret.id), [])
        doc = _return_doc(
            ret, kind=EntityType.PURCHASE_RETURN.value, kind_label="采购退货单",
            date_value=ret.return_date_l1,
            lines=[
                {
                    "product_id": a.product_id,
                    "product_name": ctx.products[a.product_id].name if a.product_id in ctx.products else None,
                    "quantity": _fmt_qty(a.quantity),
                    "total_price": _format_money(a.current_cost),
                }
                for a in allocations
            ],
            route="/supply-chain",
        )
        entry = _handling("采购退货单", [
            {"label": f"查看采购退货单 {ret.return_no}", "route": "/supply-chain"},
            {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        expected_qty = defaultdict(lambda: _ZERO)
        expected_cost = defaultdict(lambda: _ZERO)
        for allocation in allocations:
            expected_qty[allocation.product_id] -= to_decimal(allocation.quantity)
            expected_cost[allocation.product_id] += to_decimal(allocation.current_cost)
            returned_qty[(ret.original_order_id, allocation.product_id)] += to_decimal(allocation.quantity)

        actual_qty = defaultdict(lambda: _ZERO)
        actual_cost = defaultdict(lambda: _ZERO)
        for move in ctx.stock_moves:
            if (move.source_type == purchase_reverse
                    and move.cause_source_type == EntityType.PURCHASE_RETURN.value
                    and move.cause_source_id == ret.id):
                actual_qty[move.product_id] += to_decimal(move.quantity_l1)
                actual_cost[move.product_id] += _move_abs_cost(move)

        for product_id in sorted(set(expected_qty) | set(actual_qty)):
            expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
            actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
            product = ctx.products.get(product_id)
            item = _difference_item(
                kind="qty", expected=expected, actual=actual, higher_is_overstated=False,
                section=SECTION_ORDERS,
                category="purchase_return_quantity",
                category_label="采购退货出库数量",
                root_cause="purchase_return_quantity_mismatch",
                root_cause_label="按采购退货分摊数量推导的退货出库数量，与出入库流水不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(ret.return_date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.effective_originals(EntityType.PURCHASE_RETURN.value, ret.id)),
                basis=f"依据采购退货单 {ret.return_no} 分摊数量，与起因指向该退货单的出库流水比较",
                handling_entry=entry,
                key_suffix=f"product:{product_id}",
                notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
            )
            if item is not None:
                items.append(item)

            cost_item = _difference_item(
                kind="money",
                expected=expected_cost[product_id] if product_id in expected_cost else _ZERO,
                actual=actual_cost[product_id] if product_id in actual_cost else _ZERO,
                higher_is_overstated=True,
                section=SECTION_ORDERS,
                category="purchase_return_cost",
                category_label="采购退货成本",
                root_cause="purchase_return_cost_mismatch",
                root_cause_label="按退货分摊记录推导的退货成本，与出库流水成本不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(ret.return_date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                basis="依据采购退货分摊记录 current_cost，与起因指向该退货单的出库流水成本比较",
                handling_entry=entry,
                key_suffix=f"product:{product_id}",
                notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
            )
            if cost_item is not None:
                items.append(cost_item)

        if ctx.ledger_id is not None:
            coverage[ret.id] = _purchase_return_voucher_check(
                ctx, evidence, ret, allocations, order_map, doc, entry, items, skipped)

        for allocation in allocations:
            key = (ret.original_order_id, allocation.product_id)
            cum_qty = returned_qty[key]
            orig_qty = original_qty[key] if key in original_qty else _ZERO
            if cum_qty > orig_qty:
                product = ctx.products.get(allocation.product_id)
                items.append(_independent_item(
                    status=ITEM_DIFFERENCE,
                    section=SECTION_ORDERS,
                    category="return_exceeds_order",
                    category_label="累计退货数量超过原单",
                    root_cause="return_exceeds_order_quantity",
                    root_cause_label="多批退货累计数量超过原采购单行数量",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(ret.return_date_l1),
                    source_document=doc,
                    related_transactions=[],
                    related_vouchers=[],
                    expected_value=_fmt_qty(orig_qty),
                    actual_value=_fmt_qty(cum_qty),
                    difference_amount=_fmt_qty(cum_qty - orig_qty),
                    direction=DIRECTION_OVERSTATED,
                    basis=f"依据采购单原行数量与各批有效退货单累计比较",
                    handling_entry=entry,
                    key_suffix=f"product:{allocation.product_id}",
                    notes=[f"商品：{product.name if product else '#' + str(allocation.product_id)}"],
                ))

    return coverage

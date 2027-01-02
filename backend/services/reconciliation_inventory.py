"""Independent inventory-cost check. Receives the independently calculated opening amount, not an order response."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from account_codes import INVENTORY_GOODS, RAW_MATERIALS
from domain.ledger_sign import signed_by_side
from domain.order_activity import order_activity
from domain.stock_valuation import stock_move_delta, stock_day_balances, invalid_stock_balance
from policy.business_date import as_business_date
from enums import RelatedDocumentKind
from operation_result import EntityType
from services.observation_period import SKIP_KIND_HISTORICAL_CUTOFF, SKIP_KIND_KEY_FACT_MISSING
from utils import to_decimal
from utils.price import MONEY_TOLERANCE, line_amount_from
from services.reconciliation_types import SECTION_INVENTORY, SECTION_LABELS
from services.reconciliation_format import ITEM_DIFFERENCE, ITEM_PENDING, DIRECTION_UNDERSTATED, DIRECTION_OVERSTATED, _make_item, _ZERO, _difference_item, _fmt_qty, _format_money, _handling, _independent_item, _iso_date, _ledger_doc, _move_abs_cost, _order_doc, _product_doc, _signed_move_value, _section_status, _item_summary
from services.reconciliation_evidence import EVIDENCE_MATCHED, EVIDENCE_DIFFERENCE, EVIDENCE_PENDING, EVIDENCE_UNCOVERED, ObjectEvidenceCollector, _source_ref_dicts
from services.reconciliation_facts import ReconciliationFacts
from services.reconciliation_format import _order_lines_view
from services.reconciliation_types import SectionCheckResult


KNOWN_INVENTORY_SOURCES = frozenset({
    EntityType.PURCHASE_ORDER.value,
    EntityType.SALE_ORDER.value,
    EntityType.SALE_RETURN.value,
    EntityType.PURCHASE_RETURN.value,
    EntityType.PRODUCT_OPENING.value,
    EntityType.PURCHASE_INVOICE_SUPPLEMENT.value,
    EntityType.INVENTORY_ADJUSTMENT.value,
    EntityType.INVENTORY_LOSS.value,
    EntityType.INVENTORY_GAIN.value,
    EntityType.INVENTORY_LOSS_APPROVED.value,
    EntityType.INVENTORY_GAIN_APPROVED.value,
    EntityType.PROJECT_ISSUE.value,
    EntityType.OPENING_BALANCE.value,
})

def _gl_source_refs(ctx: "ReconciliationFacts", codes: tuple) -> list:
    """取总账指定科目余额背后的凭证来源（按来源类型与标识，可回查才生成）。"""
    pairs = []
    for move in ctx.ledger_moves:
        for line in ctx.lines_by_move.get(move.id, []):
            if ctx.account_codes.get(line.ledger_account_id) in codes:
                pairs.append((move.source_type, move.source_id))
                break
    return _source_ref_dicts(pairs)

def _expected_inbound_cost(order, item, order_items):
    """按采购单声明的进项抵扣状态给出唯一应计入存货的成本（#489）。

    返回 (expected, pending_reason, basis)：
    - 进项已抵扣：不含税金额；
    - 进项未抵扣：含税金额，缺含税资料时 expected=None 并给出待核原因；
    - 抵扣状态未登记：expected=None，明示待核，不拿实际值反选预期。
    """
    net = to_decimal(item.total_price_l1)
    gross = None
    if item.amount_with_tax_l1 is not None:
        gross = to_decimal(item.amount_with_tax_l1)
    elif len(order_items) == 1:
        gross = to_decimal(order.total_price_l1)
    if order.input_tax_deducted_l1 is True:
        return net, None, "进项已抵扣，按不含税成本"
    if order.input_tax_deducted_l1 is False:
        if gross is None:
            return (
                None,
                "进项未抵扣但缺少含税金额资料，无法确定应有入库成本",
                "进项未抵扣，按含税成本",
            )
        return gross, None, "进项未抵扣，按含税成本"
    return None, "进项抵扣状态未登记，无法确定按不含税还是含税成本", "进项抵扣状态未登记"

def _check_temporal_stock(ctx, items, skipped):
    """Physical dated-stock invariant; not an independent cost expectation."""
    moves_by_product = defaultdict(list)
    category = "inventory_temporal_balance"
    for move in ctx.stock_moves:
        moves_by_product[move.product_id].append(move)
    for product_id, moves in moves_by_product.items():
        product = ctx.products.get(product_id)
        if product is None or any(
            m.move_date_l1 is None or m.quantity_l1 is None or m.total_cost_l2 is None
            for m in moves
        ):
            skipped.append({
                "object": f"商品 #{product_id} 历史库存数量与价值",
                "reason": "商品或库存流水业务日期、数量、成本证据不完整，无法复核业务日库存",
                "kind": SKIP_KIND_KEY_FACT_MISSING,
                "categories": [category],
                "source_kinds": [EntityType.PRODUCT.value],
                "source_ids": [product_id],
            })
            continue
        if product.track_inventory_l3 is not True:
            continue
        dated = [(as_business_date(m.move_date_l1), m) for m in moves]
        deltas = [(day, *stock_move_delta(m)) for day, m in dated]
        for day, quantity, value in stock_day_balances(deltas):
            if not invalid_stock_balance(quantity, value):
                continue
            # One earliest directly observable violation per product; a later
            # positive balance does not erase the earlier dated violation.
            is_quantity = quantity < 0
            actual = quantity if is_quantity else value
            fmt = _fmt_qty if is_quantity else _format_money
            items.append(_make_item(
                section=SECTION_INVENTORY, category=category,
                category_label="历史库存数量与价值",
                root_cause="dated_stock_balance_invalid",
                root_cause_label="业务日库存出现负量、负值或零数量残值",
                ledger=ctx.ledger_view, earliest_date=day.isoformat(),
                source_document=_product_doc(product),
                related_transactions=[{
                    "kind": RelatedDocumentKind.STOCK_MOVE, "id": m.id,
                    "date": _iso_date(m.move_date_l1),
                    "quantity": _fmt_qty(m.quantity_l1),
                    "total_cost": _format_money(m.total_cost_l2),
                    "source_type": m.source_type, "source_id": m.source_id,
                } for move_day, m in dated if move_day <= day],
                related_vouchers=[],
                # Zero is the violated bound, not a pretend independently
                # reconstructed expected accounting balance.
                expected_value=fmt(_ZERO), actual_value=fmt(actual),
                difference_amount=fmt(abs(actual)),
                direction=DIRECTION_UNDERSTATED if actual < 0 else DIRECTION_OVERSTATED,
                basis=(f"{day} 业务日累计数量 {_fmt_qty(quantity)}、"
                       f"价值 {_format_money(value)}；库存数量与价值应非负，"
                       "且零数量不得有残余价值。后续入库不能消除该历史异常。"),
                handling_entry=_handling("库存原流水", [
                    {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                ]),
                key_suffix=day.isoformat(), status=ITEM_DIFFERENCE,
                evidence_identity="self_evident",
                notes=["零值为业务不变量的边界，不是重算应有成本"],
            ))
            break


def check_inventory(ctx: ReconciliationFacts, *, unallocated_opening_value: Decimal) -> SectionCheckResult:
    evidence = ObjectEvidenceCollector(
        account_id=ctx.account_id, ledger_id=ctx.ledger_id, as_of=ctx.as_of)
    items = []
    skipped = []
    notes = []
    rounding_notes = []
    # 每次分项独立生成对象级证据，不依赖其他分项的列表。

    _check_temporal_stock(ctx, items, skipped)

    active_ob_ids = {ob.id for ob in ctx.opening_balances}
    opening_by_product = defaultdict(lambda: _ZERO)
    opening_qty_by_product = defaultdict(lambda: _ZERO)
    for move in ctx.stock_moves:
        if move.source_type == EntityType.PRODUCT_OPENING.value:
            opening_by_product[move.product_id] += _signed_move_value(move)
            opening_qty_by_product[move.product_id] += to_decimal(move.quantity_l1)

    # 有效入库金额（按采购原单明细独立推导）
    inbound_expected = defaultdict(lambda: _ZERO)
    inbound_actual = defaultdict(lambda: _ZERO)
    purchase_reverse = f"{EntityType.PURCHASE_ORDER.value}_reversal"
    purchase_base_moves = defaultdict(lambda: defaultdict(list))
    for move in ctx.stock_moves:
        is_base = (
            (move.source_type == EntityType.PURCHASE_ORDER.value)
            or (move.source_type == purchase_reverse and move.cause_source_type is None)
        )
        if is_base:
            purchase_base_moves[move.source_id][move.product_id].append(move)

    pending_inbound_products = set()
    # 已知采购、销售仍逐单核对；未知状态只影响相关商品及其总账汇总。
    unknown_product_refs = defaultdict(list)
    unknown_keys = set()
    for kind, orders, order_items in (
        (EntityType.PURCHASE_ORDER.value, ctx.purchase_orders, ctx.purchase_items),
        (EntityType.SALE_ORDER.value, ctx.sale_orders, ctx.sale_items),
    ):
        for order in orders:
            if order_activity(order.status) is not None:
                continue
            key = (kind, order.id)
            unknown_keys.add(key)
            for row in order_items.get(order.id, []):
                product = ctx.products.get(row.product_id)
                if product is None or product.track_inventory_l3:
                    unknown_product_refs[row.product_id].append(key)
    reverse_keys = {(f"{kind}_reversal", entity_id): (kind, entity_id)
                    for kind, entity_id in unknown_keys}
    for move in ctx.stock_moves:
        key = (move.source_type, move.source_id)
        if key in unknown_keys:
            unknown_product_refs[move.product_id].append(key)
        elif key in reverse_keys:
            unknown_product_refs[move.product_id].append(reverse_keys[key])
    for order in ctx.purchase_orders:
        key = (EntityType.PURCHASE_ORDER.value, order.id)
        if key in ctx.cascade_order_keys:
            continue
        if order_activity(order.status) is not True:
            continue
        order_items = ctx.purchase_items.get(order.id, [])
        for row in order_items:
            product = ctx.products.get(row.product_id)
            if product is None or not product.track_inventory_l3:
                continue
            actual_cost = sum(
                (_signed_move_value(m) for m in purchase_base_moves[order.id][row.product_id]),
                _ZERO,
            )
            inbound_actual[row.product_id] += actual_cost
            expected_cost, pending_reason, basis_note = _expected_inbound_cost(
                order, row, order_items)
            doc = _order_doc(
                order, kind=EntityType.PURCHASE_ORDER.value, kind_label="采购单",
                date_value=order.purchase_date_l1,
                lines=_order_lines_view(order_items, ctx.products),
                route=f"/supply-chain?order_id={order.id}",
            )
            entry = _handling("采购单", [
                {"label": f"查看采购单 {order.order_no}", "route": f"/supply-chain?order_id={order.id}"},
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            related_transactions = [
                {
                    "kind": RelatedDocumentKind.STOCK_MOVE, "id": m.id,
                    "date": _iso_date(m.move_date_l1),
                    "quantity": _fmt_qty(m.quantity_l1),
                    "total_cost": _format_money(m.total_cost_l2),
                    "source_type": m.source_type, "source_id": m.source_id,
                }
                for m in purchase_base_moves[order.id][row.product_id]
            ]
            related_vouchers = ctx.voucher_views(
                ctx.effective_originals(EntityType.PURCHASE_ORDER.value, order.id))
            if expected_cost is None:
                # 关键事实不足时明示待核，不用实际成本反选预期（#489）
                pending_inbound_products.add(row.product_id)
                items.append(_independent_item(
                    section=SECTION_INVENTORY,
                    category="inbound_cost",
                    category_label="采购入库成本",
                    root_cause="inbound_cost_pending_review",
                    root_cause_label="采购单缺少确定入库成本口径的关键事实，入库成本待核",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(order.purchase_date_l1),
                    source_document=doc,
                    related_transactions=related_transactions,
                    related_vouchers=related_vouchers,
                    expected_value=None,
                    actual_value=_format_money(actual_cost),
                    difference_amount=None,
                    direction=None,
                    basis=f"{basis_note}：{pending_reason}；依据采购单 {order.order_no} 明细",
                    handling_entry=entry,
                    key_suffix=f"product:{row.product_id}",
                    status=ITEM_PENDING,
                    notes=[f"商品：{product.name}", pending_reason],
                ))
                continue
            inbound_expected[row.product_id] += expected_cost
            cost_item = _difference_item(
                kind="money", expected=expected_cost, actual=actual_cost,
                higher_is_overstated=True,
                section=SECTION_INVENTORY,
                category="inbound_cost",
                category_label="采购入库成本",
                root_cause="inbound_cost_mismatch",
                root_cause_label="按采购原单明细推导的入库成本，与入库流水成本不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(order.purchase_date_l1),
                source_document=doc,
                related_transactions=related_transactions,
                related_vouchers=related_vouchers,
                basis=f"{basis_note}；依据采购单 {order.order_no} 明细，与入库流水成本比较",
                handling_entry=entry,
                key_suffix=f"product:{row.product_id}",
                notes=[f"商品：{product.name}"],
            )
            if cost_item is not None:
                items.append(cost_item)

    # 成本调整（补票价税分离等纯价值流水，带符号）
    adjustments_by_product = defaultdict(lambda: _ZERO)
    for move in ctx.stock_moves:
        if move.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value:
            adjustments_by_product[move.product_id] += to_decimal(move.total_cost_l2)

    # 退货成本（按分摊记录）
    sale_return_expected = defaultdict(lambda: _ZERO)
    for ret in ctx.sale_returns:
        if ret.status != "posted":
            continue
        for allocation in ctx.allocations_by_return.get((EntityType.SALE_RETURN.value, ret.id), []):
            sale_return_expected[allocation.product_id] += to_decimal(allocation.current_cost)
    purchase_return_expected = defaultdict(lambda: _ZERO)
    for ret in ctx.purchase_returns:
        if ret.status != "posted":
            continue
        for allocation in ctx.allocations_by_return.get((EntityType.PURCHASE_RETURN.value, ret.id), []):
            purchase_return_expected[allocation.product_id] += to_decimal(allocation.current_cost)

    # 已结转成本（销售出库按锁定成本核对；最后一批按剩余可结转成本，保留舍入依据）
    sale_reverse = f"{EntityType.SALE_ORDER.value}_reversal"
    sale_return_reverse = {
        (m.cause_source_type, m.cause_source_id)
        for m in ctx.stock_moves
        if m.source_type == sale_reverse and m.cause_source_type is not None
    }
    purchase_return_reverse = {
        (m.cause_source_type, m.cause_source_id)
        for m in ctx.stock_moves
        if m.source_type == purchase_reverse and m.cause_source_type is not None
    }
    outbound_cost_actual = defaultdict(lambda: _ZERO)
    other_recorded = defaultdict(lambda: _ZERO)
    for move in ctx.stock_moves:
        product_id = move.product_id
        if move.source_type == EntityType.PRODUCT_OPENING.value:
            continue
        if move.source_type == EntityType.PURCHASE_ORDER.value:
            continue
        if move.source_type == purchase_reverse and move.cause_source_type is None:
            continue
        if move.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value:
            continue
        if (move.source_type == sale_reverse
                and move.cause_source_type == EntityType.SALE_RETURN.value):
            continue
        if (move.source_type == purchase_reverse
                and move.cause_source_type == EntityType.PURCHASE_RETURN.value):
            continue
        if move.source_type == EntityType.SALE_ORDER.value:
            outbound_cost_actual[product_id] += _move_abs_cost(move)
            other_recorded[product_id] += _signed_move_value(move)
            continue
        other_recorded[product_id] += _signed_move_value(move)

    # 按销售单逐行核对已结转成本（锁定成本）
    for order in ctx.sale_orders:
        if order_activity(order.status) is not True:
            continue
        key = (EntityType.SALE_ORDER.value, order.id)
        if key in ctx.cascade_order_keys:
            continue
        order_items = ctx.sale_items.get(order.id, [])
        for row in order_items:
            product = ctx.products.get(row.product_id)
            if product is None or not product.track_inventory_l3:
                continue
            expected_cost = line_amount_from(to_decimal(row.quantity_l1), to_decimal(row.unit_cost_l2))
            # 生效出库链净影响：正向出库与明细更新/恢复产生的冲红（起因单据为空）配对抵消；
            # 正常退货与红票级联冲红的起因单据非空、按各自来源核对，不混入本单出库成本（#490）。
            moves = [
                m for m in ctx.stock_moves
                if m.source_id == order.id and m.product_id == row.product_id
                and (
                    m.source_type == EntityType.SALE_ORDER.value
                    or (m.source_type == sale_reverse and m.cause_source_type is None)
                )
            ]
            actual_cost = -sum((_signed_move_value(m) for m in moves), _ZERO)
            if abs(actual_cost - expected_cost) <= MONEY_TOLERANCE:
                continue
            # 最后一批出清：按剩余可结转成本处理，保留舍入依据
            running_qty = opening_qty_by_product[row.product_id]
            running_value = opening_by_product[row.product_id] + inbound_actual[row.product_id] \
                + adjustments_by_product[row.product_id]
            residual_cleared = False
            move_ids = {m.id for m in moves}
            for move in ctx.stock_moves:
                if move.product_id != row.product_id:
                    continue
                if move.source_type == EntityType.PRODUCT_OPENING.value:
                    continue
                if move.source_type == EntityType.PURCHASE_ORDER.value:
                    running_qty += to_decimal(move.quantity_l1)
                    running_value += _signed_move_value(move)
                elif move.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value:
                    running_value += to_decimal(move.total_cost_l2)
                elif move.source_type == purchase_reverse and move.cause_source_type is None:
                    running_qty += to_decimal(move.quantity_l1)
                    running_value += _signed_move_value(move)
                elif move.id in move_ids:
                    before_value = running_value
                    running_qty += to_decimal(move.quantity_l1)
                    running_value += _signed_move_value(move)
                    if (to_decimal(move.quantity_l1) < 0 and running_qty == 0
                            and abs(_move_abs_cost(move) - before_value) <= MONEY_TOLERANCE):
                        residual_cleared = True
                        rounding_notes.append({
                            "product_id": row.product_id,
                            "product_name": product.name,
                            "sale_order_id": order.id,
                            "sale_order_no": order.order_no,
                            "locked_cost": _format_money(expected_cost),
                            "cleared_cost": _format_money(actual_cost),
                            "residual": _format_money(actual_cost - expected_cost),
                            "basis": "最后一笔出库按剩余可结转成本结转，差额为移动加权平均舍入尾差",
                        })
                    break
                else:
                    running_qty += to_decimal(move.quantity_l1)
                    running_value += _signed_move_value(move)
            if residual_cleared:
                continue
            doc = _order_doc(
                order, kind=EntityType.SALE_ORDER.value, kind_label="销售单",
                date_value=order.sale_date_l1,
                lines=_order_lines_view(order_items, ctx.products),
                route=f"/sales-customers?order_id={order.id}",
            )
            entry = _handling("销售单", [
                {"label": f"查看销售单 {order.order_no}", "route": f"/sales-customers?order_id={order.id}"},
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            cost_item = _difference_item(
                kind="money", expected=expected_cost, actual=actual_cost,
                higher_is_overstated=True,
                section=SECTION_INVENTORY,
                category="outbound_cost",
                category_label="销售出库结转成本",
                root_cause="outbound_cost_mismatch",
                root_cause_label="按销售单锁定单位成本推导的结转成本，与出库流水成本不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(order.sale_date_l1),
                source_document=doc,
                related_transactions=[
                    {
                        "kind": RelatedDocumentKind.STOCK_MOVE, "id": m.id,
                        "date": _iso_date(m.move_date_l1),
                        "quantity": _fmt_qty(m.quantity_l1),
                        "total_cost": _format_money(m.total_cost_l2),
                    }
                    for m in moves
                ],
                related_vouchers=ctx.voucher_views(
                    ctx.effective_originals(EntityType.SALE_ORDER.value, order.id)),
                basis=(
                    f"依据销售单 {order.order_no} 明细锁定单位成本 {row.unit_cost_l2} × 数量 "
                    f"{row.quantity_l1} 推导应结转成本，与出库流水成本比较"
                ),
                handling_entry=entry,
                key_suffix=f"product:{row.product_id}",
                notes=[f"商品：{product.name}"],
            )
            if cost_item is not None:
                items.append(cost_item)

    # 逐商品重算剩余价值：期初 + 有效入库 + 成本调整 + 销售退货 - 采购退货 + 其他流水
    product_ids = set()
    for move in ctx.stock_moves:
        product = ctx.products.get(move.product_id)
        if product is not None and product.track_inventory_l3:
            product_ids.add(move.product_id)
    for product in ctx.products.values():
        if product.track_inventory_l3 and ctx.inventory_snapshot is not None \
                and product.id in ctx.inventory_snapshot:
            product_ids.add(product.id)

    product_ids.update(unknown_product_refs)
    expected_remaining = {}
    for product_id in sorted(product_ids):
        product = ctx.products.get(product_id)
        if product_id in pending_inbound_products or product_id in unknown_product_refs:
            status_unknown = product_id in unknown_product_refs
            pending_reason = (
                "该商品原订单状态待核，无法确定应有剩余价值" if status_unknown
                else "存在入库成本待核的采购单，库存剩余价值无法确定"
            )
            cache_row = ctx.inventory_snapshot.get(product_id) if ctx.inventory_snapshot is not None else None
            actual_value = (
                _format_money(cache_row["total_value"])
                if status_unknown and cache_row is not None and cache_row.get("total_value") is not None else None
            )
            items.append(_independent_item(
                section=SECTION_INVENTORY,
                category="inventory_cache_value",
                category_label="库存明细剩余价值",
                root_cause="inventory_cache_pending_review",
                root_cause_label=pending_reason,
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=_product_doc(product) if product else {
                    "kind": EntityType.PRODUCT.value, "kind_label": "商品",
                    "id": product_id, "no": f"#{product_id}", "found": False,
                    "name": None, "route": "/inventory-goods?tab=inventory",
                    "route_label": f"商品 #{product_id}", "lines": [],
                },
                related_transactions=[],
                related_vouchers=[],
                expected_value=None,
                actual_value=actual_value,
                actual_display=actual_value if actual_value is not None else "待核",
                difference_amount=None,
                direction=None,
                basis=pending_reason + "；不按实际数反推应有剩余价值",
                handling_entry=_handling("库存明细", [
                    {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                    {"label": "查看总账凭证", "route": "/finance/books"},
                ]),
                status=ITEM_PENDING,
                notes=[pending_reason],
            ))
            if status_unknown:
                evidence.record(
                    section=SECTION_INVENTORY, category="inventory_cache_value",
                    source_document=items[-1]["source_document"],
                    outcome=EVIDENCE_PENDING, actual=actual_value,
                    source_refs=_source_ref_dicts(unknown_product_refs[product_id]),
                    reason=pending_reason, scope="该商品应有库存成本",
                )
            continue
        expected_value = (
            opening_by_product[product_id]
            + inbound_expected[product_id]
            + adjustments_by_product[product_id]
            + sale_return_expected[product_id]
            - purchase_return_expected[product_id]
            + other_recorded[product_id]
        )
        expected_remaining[product_id] = expected_value
        product = ctx.products.get(product_id)
        breakdown = (
            f"期初 {_format_money(opening_by_product[product_id])} + 采购入库 "
            f"{_format_money(inbound_expected[product_id])} + 成本调整 "
            f"{_format_money(adjustments_by_product[product_id])} + 销售退货 "
            f"{_format_money(sale_return_expected[product_id])} - 采购退货 "
            f"{_format_money(purchase_return_expected[product_id])} + 其他流水 "
            f"{_format_money(other_recorded[product_id])} = 应有剩余 {_format_money(expected_value)}"
        )
        if ctx.inventory_snapshot is None:
            continue
        cache_row = ctx.inventory_snapshot.get(product_id)
        if cache_row is None:
            if expected_value == 0:
                continue
            cache_item = _difference_item(
                kind="money", expected=expected_value, actual=None,
                higher_is_overstated=True,
                section=SECTION_INVENTORY,
                category="inventory_cache_value",
                category_label="库存明细剩余价值",
                root_cause="inventory_cache_missing",
                root_cause_label="按独立依据重算的库存剩余价值不为零，但未找到库存明细记录",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=_product_doc(product) if product else {
                    "kind": EntityType.PRODUCT.value, "kind_label": "商品",
                    "id": product_id, "no": f"#{product_id}", "found": False,
                    "name": None, "route": "/inventory-goods?tab=inventory",
                    "route_label": f"商品 #{product_id}", "lines": [],
                },
                related_transactions=[],
                related_vouchers=[],
                basis=breakdown,
                handling_entry=_handling("库存明细", [
                    {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                    {"label": "查看总账凭证", "route": "/finance/books"},
                ]),
            )
            if cache_item is not None:
                items.append(cache_item)
            continue
        actual_value = to_decimal(cache_row.get("total_value"))
        cache_item = _difference_item(
            kind="money", expected=expected_value, actual=actual_value,
            higher_is_overstated=True,
            section=SECTION_INVENTORY,
            category="inventory_cache_value",
            category_label="库存明细剩余价值",
            root_cause="inventory_cache_value_mismatch",
            root_cause_label="按期初、有效入库、成本调整与已结转成本重算的剩余价值，与库存明细不一致",
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_product_doc(product) if product else {
                "kind": EntityType.PRODUCT.value, "kind_label": "商品",
                "id": product_id, "no": f"#{product_id}", "found": False,
                "name": None, "route": "/inventory-goods?tab=inventory",
                "route_label": f"商品 #{product_id}", "lines": [],
            },
            related_transactions=[],
            related_vouchers=[],
            basis=breakdown,
            handling_entry=_handling("库存明细", [
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
        )
        if cache_item is not None:
            items.append(cache_item)

    # 总账存货余额（1403/1405）与应有剩余 + 未分摊期初金额比较
    unallocated = unallocated_opening_value
    inventory_gl_scope = (
        "按商品独立重算的库存剩余价值合计加未分摊期初，"
        f"与总账存货科目（{RAW_MATERIALS}/{INVENTORY_GOODS}）余额比较"
    )
    inventory_gl_refs = _gl_source_refs(ctx, (RAW_MATERIALS, INVENTORY_GOODS))
    if ctx.ledger_id is not None and (pending_inbound_products or unknown_product_refs):
        gl_inventory_text = _format_money(
            ctx.gl_balance_prefix((RAW_MATERIALS, INVENTORY_GOODS)))
        pending_label = (
            "存在原订单状态待核的库存商品，总账存货应有余额无法确定" if unknown_product_refs
            else "存在入库成本待核的采购单，总账存货应有余额无法确定"
        )
        items.append(_independent_item(
            section=SECTION_INVENTORY,
            category="inventory_gl_value",
            category_label="总账存货余额",
            root_cause="inventory_gl_pending_review",
            root_cause_label=pending_label,
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            related_transactions=[],
            related_vouchers=[],
            expected_value=None,
            actual_value=gl_inventory_text,
            actual_display=gl_inventory_text,
            difference_amount=None,
            direction=None,
            basis=pending_label + "；不按实际数反推总账存货应有余额",
            handling_entry=_handling("总账存货", [
                {"label": "查看总账凭证", "route": "/finance/books"},
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            ]),
            status=ITEM_PENDING,
            notes=[pending_label],
        ))
        evidence.record(
            section=SECTION_INVENTORY,
            category="inventory_gl_value",
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            outcome=EVIDENCE_PENDING,
            expected=None,
            actual=gl_inventory_text,
            evidence_identity="independent",
            source_refs=_source_ref_dicts(
                sorted(unknown_keys) + [(ref["source_type"], ref["source_id"]) for ref in inventory_gl_refs]),
            reason=pending_label,
            scope=inventory_gl_scope,
        )
    elif ctx.ledger_id is not None:
        gl_inventory = ctx.gl_balance_prefix((RAW_MATERIALS, INVENTORY_GOODS))
        expected_gl = sum(expected_remaining.values(), _ZERO) + unallocated
        unverified_inventory_moves = []
        unverified_net = _ZERO
        for move in ctx.ledger_moves:
            if move.is_reversal:
                if move.reversed_entry_id in ctx.moves_by_id:
                    continue
            else:
                if move.id in ctx.reversed_ids:
                    continue
                if move.source_type in KNOWN_INVENTORY_SOURCES:
                    continue
            touches = False
            for line in ctx.lines_by_move.get(move.id, []):
                if ctx.account_codes.get(line.ledger_account_id) not in (
                    RAW_MATERIALS, INVENTORY_GOODS,
                ):
                    continue
                amount = signed_by_side(
                    to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
                if amount != _ZERO:
                    touches = True
                    unverified_net += amount
            if touches:
                unverified_inventory_moves.append(move)
        gl_item = _difference_item(
            kind="money", expected=expected_gl, actual=gl_inventory,
            higher_is_overstated=True,
            section=SECTION_INVENTORY,
            category="inventory_gl_value",
            category_label="总账存货余额",
            root_cause="inventory_gl_mismatch",
            root_cause_label="按独立依据重算的库存剩余价值，与总账存货科目余额不一致",
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            related_transactions=[],
            related_vouchers=[],
            basis=(
                f"按商品重算的应有剩余价值合计 {_format_money(sum(expected_remaining.values(), _ZERO))} 元"
                + (f" + 未分摊到商品的期初金额 {_format_money(unallocated)} 元" if unallocated != 0 else "")
                + f"，与总账存货科目（{RAW_MATERIALS}/{INVENTORY_GOODS}）余额比较"
            ),
            handling_entry=_handling("总账存货", [
                {"label": "查看总账凭证", "route": "/finance/books"},
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            ]),
        )
        if gl_item is not None:
            items.append(gl_item)
        if gl_item is not None:
            inventory_outcome = EVIDENCE_DIFFERENCE
            inventory_reason = "按独立依据重算的库存剩余价值，与总账存货科目余额不一致"
        elif unverified_inventory_moves:
            inventory_outcome = EVIDENCE_UNCOVERED
            inventory_reason = (
                f"总账存货余额与应有数一致，但存在 {len(unverified_inventory_moves)} 张"
                f"无业务单据对应的凭证（存货净额 {_format_money(unverified_net)} 元），"
                "无法证明原错已排除"
            )
        else:
            inventory_outcome = EVIDENCE_MATCHED
            inventory_reason = "独立重算的应有余额与总账存货科目余额一致"
        evidence.record(
            section=SECTION_INVENTORY,
            category="inventory_gl_value",
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            outcome=inventory_outcome,
            expected=expected_gl,
            actual=gl_inventory,
            evidence_identity="independent",
            source_refs=inventory_gl_refs,
            reason=inventory_reason,
            scope=inventory_gl_scope,
        )
    else:
        skipped.append({
            "object": "总账存货余额",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["inventory_gl_value"],
        })

    if ctx.inventory_snapshot is None:
        skipped.append({
            "object": "库存明细剩余价值",
            "reason": "未提供库存缓存快照（按截止日期核对时跳过当前缓存）",
            "kind": SKIP_KIND_HISTORICAL_CUTOFF,
            "categories": ["inventory_cache_value"],
        })

    section = {
        "key": SECTION_INVENTORY,
        "label": SECTION_LABELS[SECTION_INVENTORY],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "rounding_notes": rounding_notes,
        "coverage": {
            "scanned": {
                "tracked_products": len(product_ids),
                "purchase_orders": len(ctx.purchase_orders),
                "sale_orders": len(ctx.sale_orders),
                "adjustment_moves": sum(
                    1 for m in ctx.stock_moves
                    if m.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value
                ),
            },
            "skipped": skipped,
            "checked_categories": [
                "inbound_cost", "outbound_cost", "inventory_cache_value", "inventory_gl_value",
                "inventory_temporal_balance",
            ],
            "note": (
                "从期初、有效入库金额、成本调整与已结转成本重算剩余价值，再比库存明细与总账；"
                "仅有金额的期初单列在期初与报表分项，不假定数量为零。"
            ),
        },
    }
    return SectionCheckResult(section=section, object_evidence=evidence.rows)

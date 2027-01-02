"""供应商应付：按采购单、退货、付款归属和总账分户分别核对。"""
from __future__ import annotations

from collections import defaultdict
from typing import Mapping

import models
from account_codes import ACCOUNTS_PAYABLE
from domain.ledger_sign import signed_by_side
from domain.order_activity import order_activity
from domain.settlement_source import (
    CONFIRMED,
    assess_reversal_origin,
    assess_settlement_source,
    owned_document,
    strict_document_ref,
)
from enums import PaymentMethod
from operation_result import EntityType
from services.observation_period import SKIP_KIND_KEY_FACT_MISSING
from services.reconciliation_evidence import (
    EVIDENCE_DIFFERENCE,
    EVIDENCE_MATCHED,
    EVIDENCE_UNCOVERED,
    ObjectEvidenceCollector,
    _source_ref_dicts,
)
from services.reconciliation_facts import expected_purchase_return_scope
from services.reconciliation_format import (
    _ZERO,
    ITEM_DIFFERENCE,
    _difference_item,
    _direction,
    _format_money,
    _handling,
    _independent_item,
    _iso_date,
    _ledger_doc,
    _order_doc,
    _order_lines_view,
)
from services.reconciliation_order_checks import (
    has_post_cutoff_activity,
    journal_source,
    payment_status_item,
    pending_order_balance,
    record_aggregate_balance,
    unknown_order_partners,
)
from services.reconciliation_settlement_checks import (
    check_cash_voucher_partner,
    check_settlement_target,
)
from services.reconciliation_types import SECTION_FUNDS
from services.reconciliation_views import OrderCheckFacts, PayableCheckFacts, SettlementCheckFacts
from utils import to_decimal
from utils.price import MONEY_TOLERANCE

PAYMENT_TYPE_PURCHASE = "purchase"


_AP_OTHER_SOURCE_LABELS = {
    EntityType.EXPENSE.value: "费用单",
    EntityType.FIXED_ASSET.value: "固定资产",
    EntityType.FIXED_ASSET_PURCHASE.value: "固定资产采购",
    "payment:fixed_asset": "固定资产付款",
    "payment:expense": "费用付款",
    "payment:salary": "工资付款",
    "payment:tax": "缴税付款",
    "payment:unknown": "付款（付款记录缺失或不在截止日范围内）",
    "payment:purchase_unknown": "采购类付款（核销对象未核实）",
    "reverse_entry:unknown": "冲红凭证（原凭证未核实）",
    "purchase_return:unknown": "采购退货（原采购责任科目未核实）",
}


def _ap_source_label(source: str) -> str:
    return _AP_OTHER_SOURCE_LABELS.get(source, source)


def _ap_payment_source(payment, order_map: dict, fixed_asset_ids: set, account_id: int) -> str:
    """采购类付款共用明确原单的归属事实，预期数仍从原订单/付款独立计算。"""
    if payment is None:
        return "payment:unknown"
    if payment.payment_type != PAYMENT_TYPE_PURCHASE:
        return f"payment:{payment.payment_type}"
    source = owned_document(EntityType.PAYMENT.value, payment.id,
                            payment.account_id, payment.payment_date_l1)
    declared = strict_document_ref(payment.settled_entity_type, payment.settled_entity_id)
    observed = None
    if payment.settled_entity_type == EntityType.PURCHASE_ORDER.value:
        order = order_map.get(payment.settled_entity_id)
        if order is not None:
            observed = owned_document(EntityType.PURCHASE_ORDER.value, order.id, order.account_id,
                                      order.purchase_date_l1)
    elif (payment.settled_entity_type == EntityType.FIXED_ASSET.value
          and payment.settled_entity_id in fixed_asset_ids):
        # 资产 ID 已在本账套独立查询确认；折旧日不能冒充真实付款日期。
        observed = owned_document(EntityType.FIXED_ASSET.value, payment.settled_entity_id, account_id)
    fact = assess_settlement_source(account_id, source, declared, observed)
    if not fact.confirmed:
        return "payment:purchase_unknown"
    if fact.observed_target.ref.matches(EntityType.PURCHASE_ORDER):
        return EntityType.PAYMENT.value
    return "payment:fixed_asset"


def check_payables(ctx: PayableCheckFacts, evidence: ObjectEvidenceCollector, items: list, skipped: list, mirrors: dict, *, settlement_facts: SettlementCheckFacts, order_facts: OrderCheckFacts,
                    purchase_return_coverage: Mapping[int, str]) -> None:
    order_map = {o.id: o for o in ctx.purchase_orders}
    payments_by_order = defaultdict(list)
    for payment in ctx.payments:
        if payment.settled_entity_type == EntityType.PURCHASE_ORDER.value and payment.settled_entity_id:
            payments_by_order[payment.settled_entity_id].append(payment)

    # 指定截止日也核对能复核的付款状态：按截止日前有效付款重算应有状态（#493）
    for order in ctx.purchase_orders:
        if order.payment_method == PaymentMethod.PRIVATE_ADVANCE:
            continue
        order_payments = [
            p for p in payments_by_order.get(order.id, [])
            if p.payment_type == PAYMENT_TYPE_PURCHASE
        ]
        for payment in order_payments:
            check_cash_voucher_partner(settlement_facts, evidence, items, order=order, cash=payment, receipt=False,
                                        mirror=mirrors.get(payment.id))
        activity = order_activity(order.status)
        if activity is None:
            skipped.append({
                "object": order.order_no, "reason": "原单状态待核，不能推导应有收付款状态",
                "kind": SKIP_KIND_KEY_FACT_MISSING,
                "categories": ["purchase_order_payment_status"],
                "source_kinds": [EntityType.PURCHASE_ORDER.value], "source_ids": [order.id],
            })
        if not activity:
            continue
        for payment in order_payments:
            check_settlement_target(settlement_facts, evidence, items, order=order, cash=payment, receipt=False)
        paid = sum((to_decimal(p.amount_l1) for p in order_payments), _ZERO)
        doc = _order_doc(
            order, kind=EntityType.PURCHASE_ORDER.value, kind_label="采购单",
            date_value=order.purchase_date_l1,
            lines=_order_lines_view(ctx.purchase_items.get(order.id, []), ctx.products),
            route=f"/supply-chain?order_id={order.id}",
        )
        entry = _handling("采购单", [
            {"label": f"查看采购单 {order.order_no}", "route": f"/supply-chain?order_id={order.id}"},
            {"label": "查看付款流水", "route": "/funds/transactions"},
        ])
        item = payment_status_item(
            ctx=order_facts, order=order, purchase=True,
            settled=paid, actual_status=order.payment_status,
            category="purchase_order_payment_status",
            category_label="采购单付款状态",
            root_cause="purchase_order_payment_status_mismatch",
            root_cause_label="按有效付款净额推导的付款状态，与单据记录状态不一致",
            doc=doc,
            related_transactions=[
                {
                    "kind": EntityType.PAYMENT.value, "id": p.id,
                    "date": _iso_date(p.payment_date_l1),
                    "amount": _format_money(p.amount_l1),
                }
                for p in order_payments
            ],
            entry=entry,
            earliest_date=_iso_date(order.purchase_date_l1),
        )
        if item is None:
            continue
        if (item["status"] == ITEM_DIFFERENCE and ctx.as_of is not None
                and has_post_cutoff_activity(order_facts, "purchase", order.id)):
            skipped.append({
                "object": f"采购单 {order.order_no} 付款状态",
                "reason": (
                    "截止日后仍有收付款或退货记录，当前单据付款状态无法还原为截止日状态，"
                    "未复核"
                ),
                "categories": ["purchase_order_payment_status"],
                "source_ids": [order.id],
            })
            continue
        items.append(item)

    if ctx.ledger_id is None:
        skipped.append({
            "object": "应付账款总账核对",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["gl_payable_balance"],
        })
        return
    ap_lines = ctx.ap_gl_lines()
    asset_refs = {
        p.settled_entity_id for p in ctx.payments
        if p.payment_type == PAYMENT_TYPE_PURCHASE
        and p.settled_entity_type == EntityType.FIXED_ASSET.value
        and p.settled_entity_id
    }
    # 资产开始折旧日期不是付款业务日期；这里仅核实资产属于本账本，
    # 款项/凭证是否在截止日内由 ctx 的独立日期过滤决定。
    fixed_asset_ids = {row[0] for row in ctx.db.query(models.FixedAsset.id).filter(
        models.FixedAsset.account_id == ctx.account_id,
        models.FixedAsset.id.in_(asset_refs),
    )} if asset_refs else set()
    payment_sources = {
        p.id: _ap_payment_source(p, order_map, fixed_asset_ids, ctx.account_id) for p in ctx.payments
    }
    # 正向和冲销镜像均按原采购单认定应付科目。公司挂账采购后由个人代付，
    # 实际仍借 2202、贷 2241；已按个人垫付入账的采购清的是 2241。
    purchase_ap_payments = [
        p for p in ctx.payments
        if payment_sources[p.id] == EntityType.PAYMENT.value
        and order_map[p.settled_entity_id].payment_method != PaymentMethod.PRIVATE_ADVANCE
    ]
    purchase_sources = {
        EntityType.PURCHASE_ORDER.value,
        EntityType.PURCHASE_RETURN.value,
        EntityType.PURCHASE_INVOICE_SUPPLEMENT.value,
        EntityType.PAYMENT.value,
        EntityType.OPENING_BALANCE.value,
    }
    # 按来源分项：采购、退货与采购付款来源独立核对；费用/资产等其他来源单列跳过清单（#488）。
    return_scopes={ret.id:expected_purchase_return_scope(ctx.account_id,ret,order_map)[0]
                   for ret in ctx.purchase_returns if ret.status=='posted'}
    purchase_ap_rets=[ret for ret in ctx.purchase_returns if return_scopes.get(ret.id)==ACCOUNTS_PAYABLE]
    unknown_return_ids={identity for identity,code in return_scopes.items() if code is None}
    purchase_ap_lines = []
    other_sources = defaultdict(lambda: _ZERO)
    for move, line in ap_lines:
        source_type, source_id = move.source_type, move.source_id
        if source_type == EntityType.REVERSE_ENTRY.value:
            original = ctx.moves_by_id.get(move.reversed_entry_id)
            fact = assess_reversal_origin(
                ctx.ledger_id, journal_source(move),
                journal_source(original) if original is not None else None)
            if fact.status == CONFIRMED:
                source_type, source_id = fact.original_source.source_type, fact.original_source.source_id
            else:
                source_type = "reverse_entry:unknown"
        if source_type == EntityType.PAYMENT.value:
            source_type = payment_sources.get(source_id, "payment:unknown")
        if source_type == EntityType.PURCHASE_RETURN.value and (
                source_id not in return_scopes or source_id in unknown_return_ids):
            source_type = "purchase_return:unknown"
        if source_type in purchase_sources:
            purchase_ap_lines.append((move, line))
        else:
            other_sources[source_type] += signed_by_side(
                to_decimal(line.debit_l2), to_decimal(line.credit_l2), "credit_net")
    if other_sources:
        detail = "、".join(
            f"{_ap_source_label(source)} {_format_money(balance)} 元"
            for source, balance in sorted(other_sources.items())
        )
        skipped.append({
            "object": "应付账款其他来源核对",
            "reason": (
                f"总账应付存在费用/资产等其他来源（{detail}），"
                "未纳入采购来源核对；采购、退货与付款来源继续独立核对"
            ),
        })

    opening_ap = sum((to_decimal(ob.accounts_payable_l1) for ob in ctx.opening_balances), _ZERO)
    orders_total = sum(
        (to_decimal(o.total_price_l1) for o in ctx.purchase_orders
         if order_activity(o.status) is True
         and o.payment_method != PaymentMethod.PRIVATE_ADVANCE), _ZERO)
    returns_total = sum(
        (to_decimal(r.total_with_tax_l1) for r in purchase_ap_rets), _ZERO)
    payments_total = sum((to_decimal(p.amount_l1) for p in purchase_ap_payments), _ZERO)
    # 总账应付余额为贷方余额：credit - debit；只取采购来源，与应有数同口径
    gl_ap = sum(
        (signed_by_side(to_decimal(line.debit_l2), to_decimal(line.credit_l2), "credit_net")
         for _move, line in purchase_ap_lines),
        _ZERO,
    )
    expected_ap = opening_ap + orders_total - returns_total - payments_total
    ap_order_ids = {row.original_order_id for row in purchase_ap_rets}
    ap_order_ids.update(row.settled_entity_id for row in purchase_ap_payments)
    for move, _line in purchase_ap_lines:
        if move.source_type == EntityType.PURCHASE_ORDER.value:
            ap_order_ids.add(move.source_id)
        elif move.source_type == EntityType.REVERSE_ENTRY.value:
            original = ctx.moves_by_id.get(move.reversed_entry_id)
            fact = assess_reversal_origin(
                ctx.ledger_id, journal_source(move),
                journal_source(original) if original is not None else None,
            )
            if fact.status == CONFIRMED and fact.original_source.source_type == EntityType.PURCHASE_ORDER.value:
                ap_order_ids.add(fact.original_source.source_id)
    unknown_orders = [
        order for order in ctx.purchase_orders
        if order_activity(order.status) is None and (
            order.payment_method != PaymentMethod.PRIVATE_ADVANCE or order.id in ap_order_ids
        )
    ]
    ap_item = None if unknown_orders else _difference_item(
        kind="money", expected=expected_ap, actual=gl_ap,
        higher_is_overstated=True,
        section=SECTION_FUNDS,
        category="gl_payable_balance",
        category_label="总账应付账款余额",
        root_cause="gl_payable_balance_mismatch",
        root_cause_label="按采购单、采购退货与付款净额推导的应付余额，与总账应付科目余额不一致",
        ledger=ctx.ledger_view,
        earliest_date=None,
        source_document=_ledger_doc(ctx.ledger_id, ctx.account),
        related_transactions=[],
        related_vouchers=[],
        basis=(
            f"期初应付 {_format_money(opening_ap)} + 有效采购单价税合计 {_format_money(orders_total)} "
            f"- 有效采购退货 {_format_money(returns_total)} - 付款净额 {_format_money(payments_total)} "
            f"= {_format_money(expected_ap)} 元，与总账应付科目"
            f"{'采购来源' if other_sources else ''}贷方余额比较"
        ),
        handling_entry=_handling("总账应付账款", [
            {"label": "查看总账凭证", "route": "/finance/books"},
            {"label": "查看采购单", "route": "/supply-chain"},
        ]),
    )
    if ap_item is not None:
        items.append(ap_item)

    unlinked_payments = [
        p for p in ctx.payments if payment_sources[p.id] == "payment:purchase_unknown"
    ]
    unknown_sources = {"payment:unknown", "payment:purchase_unknown", "reverse_entry:unknown", "purchase_return:unknown"}
    ap_sources = (
        [(EntityType.OPENING_BALANCE.value, row.id) for row in ctx.opening_balances]
        + [(EntityType.PURCHASE_ORDER.value, row.id) for row in ctx.purchase_orders
           if row.payment_method != PaymentMethod.PRIVATE_ADVANCE]
        + [(EntityType.PURCHASE_RETURN.value, row.id) for row in ctx.purchase_returns]
        + [(EntityType.PAYMENT.value, row.id) for row in purchase_ap_payments]
    )
    # 任何已知的非采购分录仍说明全科目范围没有被独立重算。它的净额为零也
    # 不能把采购范围相符写成全2202独立相符；采购子范围仍有独立比对和历史依据。
    return_source_uncovered={ret.id for ret in purchase_ap_rets
                            if purchase_return_coverage.get(ret.id)!=EVIDENCE_MATCHED}
    source_complete = not bool(unlinked_payments or unknown_return_ids or return_source_uncovered or unknown_sources.intersection(other_sources))
    balance_scope = "purchase_sources_only" if other_sources or not source_complete else "full_account"
    ap_scope = "按期初应付、有效商品采购、采购退货及明确商品采购付款原单独立取数，与总账2202采购来源比较"
    if unknown_orders:
        pending_order_balance(
            order_facts, evidence, items, category="gl_payable_balance", label="总账应付账款余额",
            doc=_ledger_doc(ctx.ledger_id, ctx.account), actual=gl_ap,
            sources=ap_sources + [(EntityType.PURCHASE_ORDER.value, order.id) for order in unknown_orders],
            scope=ap_scope, balance_scope=balance_scope,
        )
    else:
        record_aggregate_balance(
            order_facts, evidence, items, category="gl_payable_balance", expected=expected_ap, actual=gl_ap,
            difference_item=ap_item, sources=ap_sources, balance_scope=balance_scope,
            source_complete=source_complete, scope=ap_scope,
        )
    if return_source_uncovered:
        skipped.append({'object':'采购退货来源独立核对','reason':'部分采购退货原责任来源或凭证依据尚未完整；已知采购范围仍独立比金额，不能作为全范围相符证据',
                        'categories':['gl_payable_balance'],'source_ids':sorted(return_source_uncovered)})
    if unlinked_payments or unknown_return_ids or unknown_sources.intersection(other_sources):
        # 已确定采购来源仍按独立证据比对；无法追溯的旧来源不作为整账相符
        # 证明，也不把此前异常因核对范围缩小而标为已更正。
        skipped.append({
            "object": "应付账款未核来源",
            "reason": "存在未能核实原采购单、退货、资产或付款/冲红凭证的来源，采购范围不完整；已知采购仍独立核对",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["gl_payable_balance"],
        })

    if opening_ap != 0:
        skipped.append({
            "object": "应付账款分供应商核对",
            "reason": "期初应付账款无供应商分户依据，只确认总账汇总层级",
            "categories": ["payable_by_supplier"],
        })
        return
    if unlinked_payments or unknown_return_ids or unknown_sources.intersection(other_sources):
        skipped.append({
            "object": "应付账款分供应商核对",
            "reason": "存在原单或付款来源未核实的记录，分供应商口径无法独立归属，只核对已知采购汇总层级",
            "categories": ["payable_by_supplier"],
        })
        return
    expected_by_supplier = defaultdict(lambda: _ZERO)
    for order in ctx.purchase_orders:
        if (order_activity(order.status) is True and order.supplier_id
                and order.payment_method != PaymentMethod.PRIVATE_ADVANCE):
            expected_by_supplier[order.supplier_id] += to_decimal(order.total_price_l1)
    for ret in purchase_ap_rets:
        original=order_map[ret.original_order_id]
        if original.supplier_id:
            expected_by_supplier[original.supplier_id]-=to_decimal(ret.total_with_tax_l1)
    for payment in purchase_ap_payments:
        order = order_map[payment.settled_entity_id]
        if order.supplier_id:
            expected_by_supplier[order.supplier_id] -= to_decimal(payment.amount_l1)
    actual_by_supplier = defaultdict(lambda: _ZERO)
    unassigned_ap_count = 0
    unassigned_ap_net = _ZERO
    for _move, line in purchase_ap_lines:
        if line.partner_type != EntityType.SUPPLIER.value:
            continue
        # partner_id 为 None/0 表示凭证未挂供应商主数据（如仅有往来名称文本的快速单据）：
        # 不能静默跳过，计入显式缺口（行数与净额），分供应商口径未覆盖部分只由汇总层级核对兜底。
        if not line.partner_id:
            unassigned_ap_count += 1
            # 应付为贷方余额：credit - debit
            unassigned_ap_net += signed_by_side(
                to_decimal(line.debit_l2), to_decimal(line.credit_l2), "credit_net")
            continue
        # 应付为贷方余额：credit - debit
        actual_by_supplier[line.partner_id] += signed_by_side(
            to_decimal(line.debit_l2), to_decimal(line.credit_l2), "credit_net")
    if unassigned_ap_count:
        # 部分缺口：已挂供应商的应付仍逐户比对，这里不声明 categories，
        # 避免把其他供应商已复核的差异一并标成未复核
        skipped.append({
            "object": "应付账款分供应商核对",
            "reason": (
                f"总账应付有 {unassigned_ap_count} 行未挂供应商主数据（partner_id 为空/0），"
                f"净额 {_format_money(unassigned_ap_net)} 元未纳入分供应商比对，"
                "仅由总账汇总层级核对；需分供应商核对时请补挂供应商"
            ),
        })
    related_refs = {
        order.id: (
            [(EntityType.PAYMENT.value, payment.id) for payment in payments_by_order.get(order.id, [])]
            + [(EntityType.PURCHASE_RETURN.value, ret.id)
               for ret in purchase_ap_rets if ret.original_order_id == order.id]
        ) for order in unknown_orders
    }
    pending_suppliers, party_unknown = unknown_order_partners(
        order_facts, unknown_orders, order_kind=EntityType.PURCHASE_ORDER.value,
        party_kind=EntityType.SUPPLIER.value, party_attr="supplier_id",
        related_refs=related_refs, ledger_lines=purchase_ap_lines,
    )
    supplier_ids = sorted(set(expected_by_supplier) | set(actual_by_supplier) | set(pending_suppliers))
    account_supplier_ids = {
        row[0] for row in ctx.db.query(models.Supplier.id).filter(
            models.Supplier.account_id == ctx.account_id).all()
    }
    supplier_refs = defaultdict(list)
    for order in ctx.purchase_orders:
        if order.supplier_id:
            supplier_refs[order.supplier_id].append((EntityType.PURCHASE_ORDER.value, order.id))
    for ret in purchase_ap_rets:
        original=order_map[ret.original_order_id]
        if original.supplier_id:
            supplier_refs[original.supplier_id].append((EntityType.PURCHASE_RETURN.value,ret.id))
    for payment in purchase_ap_payments:
        order = order_map[payment.settled_entity_id]
        if order.supplier_id:
            supplier_refs[order.supplier_id].append((EntityType.PAYMENT.value, payment.id))
    supplier_scope = "按供应商汇总有效采购单、采购退货与订单挂账付款净额，与总账应付分户余额比较"
    for supplier_id in sorted(set(supplier_ids) | account_supplier_ids):
        expected = expected_by_supplier[supplier_id] if supplier_id in expected_by_supplier else _ZERO
        actual = actual_by_supplier[supplier_id] if supplier_id in actual_by_supplier else _ZERO
        has_difference = abs(expected - actual) > MONEY_TOLERANCE
        supplier = ctx.db.query(models.Supplier).filter(
            models.Supplier.id == supplier_id,
            models.Supplier.account_id == ctx.account_id,
        ).first()
        doc = {
            "kind": EntityType.SUPPLIER.value,
            "kind_label": "供应商",
            "id": supplier_id,
            "no": supplier.name if supplier else f"供应商 #{supplier_id}",
            "found": supplier is not None,
            "name": supplier.name if supplier else None,
            "date": None,
            "status": None,
            "status_label": None,
            "route": "/supply-chain",
            "route_label": f"供应商 {supplier.name if supplier else '#' + str(supplier_id)}",
            "lines": [],
        }
        if party_unknown or supplier_id in pending_suppliers:
            pending_refs = ([(EntityType.PURCHASE_ORDER.value, order.id) for order in unknown_orders]
                            if party_unknown else pending_suppliers[supplier_id])
            pending_order_balance(
                order_facts, evidence, items, category="payable_by_supplier", label="分供应商应付账款余额",
                doc=doc, actual=actual, scope=supplier_scope,
                sources=[(EntityType.SUPPLIER.value, supplier_id)] + pending_refs
                        + supplier_refs.get(supplier_id, []),
            )
            continue
        if has_difference:
            items.append(_independent_item(
                status=ITEM_DIFFERENCE,
                section=SECTION_FUNDS,
                category="payable_by_supplier",
                category_label="分供应商应付账款余额",
                root_cause="payable_by_supplier_mismatch",
                root_cause_label="按该供应商采购单、退货与付款推导的应付余额，与总账分户余额不一致",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(expected),
                actual_value=_format_money(actual),
                difference_amount=_format_money(abs(actual - expected)),
                direction=_direction(expected, actual, higher_is_overstated=True),
                basis="按供应商汇总有效采购单、采购退货与订单挂账付款净额，与总账应付分户余额比较",
                handling_entry=_handling("分供应商应付", [
                    {"label": "查看总账凭证", "route": "/finance/books"},
                    {"label": "查看采购单", "route": "/supply-chain"},
                ]),
            ))
        if has_difference:
            outcome = EVIDENCE_DIFFERENCE
            reason = "按该供应商采购单、退货与可归属付款推导的应付余额，与总账分户余额不一致"
        elif unassigned_ap_count:
            outcome = EVIDENCE_UNCOVERED
            reason = (
                f"总账应付有 {unassigned_ap_count} 行未挂供应商主数据，"
                "无法证明该供应商不受这些行影响"
            )
        else:
            outcome = EVIDENCE_MATCHED
            reason = "按该供应商采购单、退货与可归属付款推导的应付余额与总账分户余额一致"
        evidence.record(
            section=SECTION_FUNDS,
            category="payable_by_supplier",
            source_document=doc,
            outcome=outcome,
            expected=expected,
            actual=actual,
            evidence_identity="independent",
            source_refs=_source_ref_dicts(
                [(EntityType.SUPPLIER.value, supplier_id)] + supplier_refs.get(supplier_id, [])
            ),
            reason=reason,
            scope=supplier_scope,
        )

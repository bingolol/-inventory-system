"""客户应收：按销售单、退货、收款归属和总账分户分别核对。"""
from __future__ import annotations

from collections import defaultdict

import models
from account_codes import ACCOUNTS_RECEIVABLE
from domain.ledger_sign import signed_by_side
from domain.order_activity import order_activity
from domain.settlement_source import CONFIRMED, assess_reversal_origin
from operation_result import EntityType
from services.observation_period import SKIP_KIND_KEY_FACT_MISSING
from services.receivable_status import invoice_linked_customer_sales
from services.reconciliation_evidence import (
    EVIDENCE_DIFFERENCE,
    EVIDENCE_MATCHED,
    EVIDENCE_PENDING,
    EVIDENCE_UNCOVERED,
    ObjectEvidenceCollector,
    _source_ref_dicts,
)
from services.reconciliation_format import (
    _ZERO,
    DIRECTION_UNDERSTATED,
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
    _partner_label,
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
from services.reconciliation_views import OrderCheckFacts, ReceivableCheckFacts, SettlementCheckFacts
from utils import to_decimal
from utils.price import MONEY_TOLERANCE


def _check_sale_order_customers(ctx: ReceivableCheckFacts, evidence: ObjectEvidenceCollector, items: list) -> list[dict]:
    """按销售单核对生效应收凭证的客户，分户余额缺资料时仍可独立核对。"""
    order_customer_scope = "逐单比较销售单原始客户与该单生效应收凭证行的往来对象，不按分户净额抵消"
    order_mismatches = []
    for order in ctx.sale_orders:
        if not order.customer_id:
            continue
        doc = _order_doc(
            order, kind=EntityType.SALE_ORDER.value, kind_label="销售单",
            date_value=order.sale_date_l1,
            lines=_order_lines_view(ctx.sale_items.get(order.id, []), ctx.products),
            route=f"/sales-customers?order_id={order.id}",
        )
        entry = _handling("销售单", [
            {"label": f"查看销售单 {order.order_no}", "route": f"/sales-customers?order_id={order.id}"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        effective_moves = ctx.effective_originals(EntityType.SALE_ORDER.value, order.id)
        order_refs = _source_ref_dicts(
            [(EntityType.SALE_ORDER.value, order.id)]
            + [(m.source_type, m.source_id) for m in effective_moves]
        )
        lines = ctx.effective_settlement_lines(
            EntityType.SALE_ORDER.value, order.id, ACCOUNTS_RECEIVABLE, "debit")
        activity = order_activity(order.status)
        if activity is None:
            evidence.record(
                section=SECTION_FUNDS, category="receivable_by_customer",
                source_document=doc, outcome=EVIDENCE_PENDING,
                actual=sum((to_decimal(line.debit_l2) for line in lines), _ZERO),
                source_refs=order_refs, reason="原销售单状态未核，不能确认生效应收",
                scope=order_customer_scope,
            )
            continue
        if not activity:
            evidence.record(
                section=SECTION_FUNDS,
                category="receivable_by_customer",
                source_document=doc,
                outcome=EVIDENCE_MATCHED if not lines else EVIDENCE_UNCOVERED,
                expected=_ZERO if not lines else to_decimal(order.total_price_l1),
                actual=sum((to_decimal(line.debit_l2) for line in lines), _ZERO),
                evidence_identity="independent",
                source_refs=order_refs,
                reason=(
                    "原销售单非完成状态且无生效应收凭证行"
                    if not lines else
                    "原销售单非完成状态但仍有生效应收凭证行，无法核对凭证客户归属"
                ),
                scope=order_customer_scope,
            )
            continue
        expected_amount = to_decimal(order.total_price_l1)
        if not lines:
            evidence.record(
                section=SECTION_FUNDS,
                category="receivable_by_customer",
                source_document=doc,
                outcome=EVIDENCE_UNCOVERED if expected_amount != _ZERO else EVIDENCE_MATCHED,
                expected=expected_amount,
                actual=_ZERO,
                evidence_identity="independent",
                source_refs=order_refs,
                reason=(
                    "该销售单尚无生效应收凭证行，无法核对凭证客户归属"
                    if expected_amount != _ZERO else "该销售单应有应收为零且无生效应收凭证行"
                ),
                scope=order_customer_scope,
            )
            continue
        wrong_lines = [
            line for line in lines
            if line.partner_type != EntityType.CUSTOMER.value
            or line.partner_id != order.customer_id
        ]
        order_customer = ctx.customer(order.customer_id)
        expected_label = (
            f"客户 {order_customer.name}" if order_customer is not None
            else _partner_label(EntityType.CUSTOMER.value, order.customer_id)
        )
        actual_partners = "、".join(sorted({
            _partner_label(line.partner_type, line.partner_id) for line in lines
        }))
        actual_amount = sum((to_decimal(line.debit_l2) for line in lines), _ZERO)
        if not wrong_lines:
            evidence.record(
                section=SECTION_FUNDS,
                category="receivable_by_customer",
                source_document=doc,
                outcome=EVIDENCE_MATCHED,
                expected=expected_amount,
                actual=actual_amount,
                evidence_identity="independent",
                source_refs=order_refs,
                reason="销售单原始客户与该单生效应收凭证往来对象一致",
                scope=order_customer_scope,
            )
            continue
        misattributed = sum(
            (to_decimal(line.debit_l2) for line in wrong_lines), _ZERO)
        order_mismatches.append({
            "order": order,
            "order_customer_id": order.customer_id,
            "partner_ids": sorted({
                line.partner_id for line in wrong_lines
                if line.partner_type == EntityType.CUSTOMER.value and line.partner_id
            }),
            "misattributed": misattributed,
        })
        items.append(_independent_item(
            status=ITEM_DIFFERENCE,
            section=SECTION_FUNDS,
            category="receivable_by_customer",
            category_label="分客户应收账款余额",
            root_cause="receivable_order_customer_mismatch",
            root_cause_label="销售单原始客户与该单生效应收凭证往来对象不一致",
            ledger=ctx.ledger_view,
            earliest_date=_iso_date(order.sale_date_l1),
            source_document=doc,
            related_transactions=[],
            related_vouchers=ctx.voucher_views(effective_moves),
            expected_value=expected_label,
            actual_value=actual_partners,
            difference_amount=_format_money(misattributed) if misattributed else None,
            direction=DIRECTION_UNDERSTATED if misattributed else None,
            basis=(
                f"销售单 {order.order_no} 原始客户为{expected_label}，"
                f"该单生效应收凭证行（科目 {ACCOUNTS_RECEIVABLE} 借方）所挂往来对象为{actual_partners}；"
                "逐单比较客户标识，不按分户净额抵消"
            ),
            handling_entry=entry,
        ))
        evidence.record(
            section=SECTION_FUNDS,
            category="receivable_by_customer",
            source_document=doc,
            outcome=EVIDENCE_DIFFERENCE,
            expected=expected_amount,
            actual=actual_amount,
            evidence_identity="independent",
            source_refs=order_refs,
            reason="销售单原始客户与该单生效应收凭证往来对象不一致",
            scope=order_customer_scope,
        )
    return order_mismatches


def _customer_balance_skip(reason: str) -> dict:
    """分户余额与销售单共用核对分类，缺口仅适用于客户余额。"""
    return {
        "object": "应收账款分客户核对",
        "reason": reason,
        "categories": ["receivable_by_customer"],
        "source_kinds": [EntityType.CUSTOMER.value],
    }


def check_receivables(ctx: ReceivableCheckFacts, evidence: ObjectEvidenceCollector, items: list, skipped: list, mirrors: dict, *, settlement_facts: SettlementCheckFacts, order_facts: OrderCheckFacts) -> None:
    orders_by_id = {o.id: o for o in ctx.sale_orders}

    # 收款归属：直接挂销售单；或挂有效销项发票，经发票→销售单→客户追溯（带截止日约束）。
    # 无法归属的收款单列，不按客户名称、金额接近、日期相同或备注猜测归属。
    receipts_by_order = defaultdict(list)
    invoice_linked_by_order = defaultdict(list)
    unattributable_receipts = []
    invalid_invoice_orders = set()
    invoice_ids = sorted({
        r.settled_entity_id for r in ctx.receipts
        if r.settled_entity_type == EntityType.INVOICE.value and r.settled_entity_id
    })
    resolved_invoices = {}
    if invoice_ids:
        for _account_id, invoice_id, sale in invoice_linked_customer_sales(
            ctx.db, (ctx.account_id,), tuple(invoice_ids), as_of=ctx.as_of,
        ).all():
            resolved_invoices[invoice_id] = sale
    for receipt in ctx.receipts:
        if receipt.settled_entity_type == EntityType.SALE_ORDER.value and receipt.settled_entity_id:
            order = orders_by_id.get(receipt.settled_entity_id)
            if order is not None:
                receipts_by_order[order.id].append(receipt)
            else:
                unattributable_receipts.append((receipt, "挂销售单但该单不在本次核对范围"))
            continue
        if receipt.settled_entity_type == EntityType.INVOICE.value and receipt.settled_entity_id:
            sale = resolved_invoices.get(receipt.settled_entity_id)
            if sale is not None and sale.id in orders_by_id:
                invoice_linked_by_order[sale.id].append(receipt)
                continue
            invoice = ctx.db.query(models.Invoice).filter(
                models.Invoice.id == receipt.settled_entity_id,
                models.Invoice.account_id == ctx.account_id,
            ).first()
            if (invoice is not None
                    and invoice.related_order_type == EntityType.SALE_ORDER.value
                    and invoice.related_order_id in orders_by_id):
                invalid_invoice_orders.add(invoice.related_order_id)
            unattributable_receipts.append(
                (receipt, "挂发票但发票关联在截止日不成立或缺少有效销售单"))
            continue
        unattributable_receipts.append((receipt, "收款未挂销售单或有效发票"))

    # 逐单收款状态：按有效退货净额与有效收款（含可归属的挂票收款）推导，超收（预收）与跨期不误拦
    for order in ctx.sale_orders:
        order_receipts = (
            receipts_by_order.get(order.id, []) + invoice_linked_by_order.get(order.id, [])
        )
        for receipt in order_receipts:
            check_cash_voucher_partner(settlement_facts, evidence, items, order=order, cash=receipt, receipt=True,
                                        mirror=mirrors.get(receipt.id))
        activity = order_activity(order.status)
        if activity is None:
            skipped.append({
                "object": order.order_no, "reason": "原单状态待核，不能推导应有收付款状态",
                "kind": SKIP_KIND_KEY_FACT_MISSING,
                "categories": ["sale_order_payment_status"],
                "source_kinds": [EntityType.SALE_ORDER.value], "source_ids": [order.id],
            })
        if not activity:
            continue
        for receipt in order_receipts:
            check_settlement_target(settlement_facts, evidence, items, order=order, cash=receipt, receipt=True)
        net_received = sum(
            (to_decimal(r.amount_l1) for r in order_receipts), _ZERO)
        doc = _order_doc(
            order, kind=EntityType.SALE_ORDER.value, kind_label="销售单",
            date_value=order.sale_date_l1,
            lines=_order_lines_view(ctx.sale_items.get(order.id, []), ctx.products),
            route=f"/sales-customers?order_id={order.id}",
        )
        entry = _handling("销售单", [
            {"label": f"查看销售单 {order.order_no}", "route": f"/sales-customers?order_id={order.id}"},
            {"label": "查看收款流水", "route": "/funds/transactions"},
        ])
        item = payment_status_item(
            ctx=order_facts, order=order, purchase=False,
            settled=net_received, actual_status=order.payment_status,
            category="sale_order_payment_status",
            category_label="销售单收款状态",
            root_cause="sale_order_payment_status_mismatch",
            root_cause_label="按有效收款净额推导的收款状态，与单据记录状态不一致",
            doc=doc,
            related_transactions=[
                {
                    "kind": EntityType.RECEIPT.value, "id": r.id,
                    "date": _iso_date(r.receipt_date_l1),
                    "amount": _format_money(r.amount_l1),
                }
                for r in order_receipts
            ],
            entry=entry,
            earliest_date=_iso_date(order.sale_date_l1),
        )
        if item is None:
            continue
        if item["status"] == ITEM_DIFFERENCE:
            if unattributable_receipts:
                skipped.append({
                    "object": f"销售单 {order.order_no} 收款状态",
                    "reason": "存在无法归属的收款，逐单收款状态无法独立推导，未复核",
                    "categories": ["sale_order_payment_status"],
                    "source_ids": [order.id],
                })
                continue
            if order.id in invalid_invoice_orders:
                skipped.append({
                    "object": f"销售单 {order.order_no} 收款状态",
                    "reason": "挂发票收款在截止日的发票关联不成立，逐单收款状态无法独立推导，未复核",
                    "categories": ["sale_order_payment_status"],
                    "source_ids": [order.id],
                })
                continue
            if (ctx.as_of is not None
                    and has_post_cutoff_activity(order_facts, "sale", order.id)):
                skipped.append({
                    "object": f"销售单 {order.order_no} 收款状态",
                    "reason": (
                        "截止日后仍有收退款或退货记录，当前单据收款状态无法还原为截止日状态，"
                        "未复核"
                    ),
                    "categories": ["sale_order_payment_status"],
                    "source_ids": [order.id],
                })
                continue
        items.append(item)

    if ctx.ledger_id is None:
        skipped.append({
            "object": "应收账款总账核对",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["gl_receivable_balance", "receivable_by_customer"],
        })
        return
    order_mismatches = _check_sale_order_customers(ctx, evidence, items)
    ar_lines = ctx.ar_gl_lines()
    known_sources = {
        EntityType.SALE_ORDER.value,
        EntityType.SALE_RETURN.value,
        EntityType.RECEIPT.value,
        EntityType.OPENING_BALANCE.value,
        EntityType.REVERSE_ENTRY.value,
    }
    unknown = set()
    for move, _line in ar_lines:
        source_type = move.source_type
        if source_type == EntityType.REVERSE_ENTRY.value:
            original = ctx.moves_by_id.get(move.reversed_entry_id)
            fact = assess_reversal_origin(
                ctx.ledger_id, journal_source(move),
                journal_source(original) if original is not None else None)
            source_type = (fact.original_source.source_type if fact.status == CONFIRMED
                           else "reverse_entry:unknown")
        if source_type not in known_sources:
            unknown.add(source_type)
    if unknown:
        skipped.append({
            "object": "应收账款总账核对",
            "reason": f"总账应收存在其他来源（{'、'.join(sorted(str(x) for x in unknown))}），本次只核对订单、退货与收款的明细一致性",
            **({"kind": SKIP_KIND_KEY_FACT_MISSING}
               if "reverse_entry:unknown" in unknown or None in unknown else {}),
            "categories": ["gl_receivable_balance"],
        })
        skipped.append(_customer_balance_skip("总账应收含其他来源，无法独立推算分客户余额"))
        return

    # 汇总层级
    opening_ar = sum((to_decimal(ob.accounts_receivable_l1) for ob in ctx.opening_balances), _ZERO)
    orders_total = sum(
        (to_decimal(o.total_price_l1) for o in ctx.sale_orders
         if order_activity(o.status) is True), _ZERO)
    returns_total = sum(
        (to_decimal(r.total_with_tax_l1) for r in ctx.sale_returns if r.status == "posted"), _ZERO)
    receipts_total = sum((to_decimal(r.amount_l1) for r in ctx.receipts), _ZERO)
    expected_ar = opening_ar + orders_total - returns_total - receipts_total
    gl_ar = ctx.gl_balances[ACCOUNTS_RECEIVABLE]
    unknown_orders = [order for order in ctx.sale_orders if order_activity(order.status) is None]
    ar_scope = "按期初、销售单、销售退货及收款原单独立取数，与同账套总账应收科目比较"
    ar_item = None if unknown_orders else _difference_item(
        kind="money", expected=expected_ar, actual=gl_ar,
        higher_is_overstated=True,
        section=SECTION_FUNDS,
        category="gl_receivable_balance",
        category_label="总账应收账款余额",
        root_cause="gl_receivable_balance_mismatch",
        root_cause_label="按销售单、销售退货与收款净额推导的应收余额，与总账应收科目余额不一致",
        ledger=ctx.ledger_view,
        earliest_date=None,
        source_document=_ledger_doc(ctx.ledger_id, ctx.account),
        related_transactions=[],
        related_vouchers=[],
        basis=(
            f"期初应收 {_format_money(opening_ar)} + 有效销售单价税合计 {_format_money(orders_total)} "
            f"- 有效销售退货 {_format_money(returns_total)} - 收款净额 {_format_money(receipts_total)} "
            f"= {_format_money(expected_ar)} 元，与总账应收科目余额比较"
        ),
        handling_entry=_handling("总账应收账款", [
            {"label": "查看总账凭证", "route": "/finance/books"},
            {"label": "查看销售单", "route": "/sales-customers"},
        ]),
    )
    if ar_item is not None:
        items.append(ar_item)
    ar_sources = (
        [(EntityType.OPENING_BALANCE.value, row.id) for row in ctx.opening_balances]
        + [(EntityType.SALE_ORDER.value, row.id) for row in ctx.sale_orders]
        + [(EntityType.SALE_RETURN.value, row.id) for row in ctx.sale_returns]
        + [(EntityType.RECEIPT.value, row.id) for row in ctx.receipts]
    )
    if unknown_orders:
        pending_order_balance(
            order_facts, evidence, items, category="gl_receivable_balance", label="总账应收账款余额",
            doc=_ledger_doc(ctx.ledger_id, ctx.account), actual=gl_ar,
            sources=ar_sources, scope=ar_scope, balance_scope="full_account",
        )
    else:
        record_aggregate_balance(
            order_facts, evidence, items, category="gl_receivable_balance", expected=expected_ar, actual=gl_ar,
            difference_item=ar_item, sources=ar_sources, balance_scope="full_account", scope=ar_scope,
        )

    if opening_ar != 0:
        skipped.append(_customer_balance_skip("期初应收账款无客户分户依据，无法独立推算分客户余额"))
        return
    if unattributable_receipts:
        detail = "；".join(
            f"收款 #{receipt.id} {_format_money(receipt.amount_l1)} 元（{reason}）"
            for receipt, reason in unattributable_receipts[:5]
        )
        if len(unattributable_receipts) > 5:
            detail += f" 等共 {len(unattributable_receipts)} 笔"
        skipped.append(_customer_balance_skip(
            f"存在无法归属到客户的收款（{detail}），无法独立推算分客户余额"
        ))
        return

    expected_by_customer = defaultdict(lambda: _ZERO)
    customer_refs = defaultdict(list)
    for order in ctx.sale_orders:
        if order_activity(order.status) is True and order.customer_id:
            expected_by_customer[order.customer_id] += to_decimal(order.total_price_l1)
            customer_refs[order.customer_id].append((EntityType.SALE_ORDER.value, order.id))
    for ret in ctx.sale_returns:
        if ret.status == "posted" and ret.customer_id:
            expected_by_customer[ret.customer_id] -= to_decimal(ret.total_with_tax_l1)
            customer_refs[ret.customer_id].append((EntityType.SALE_RETURN.value, ret.id))
    for order_id, attributed_receipts in (
        list(receipts_by_order.items()) + list(invoice_linked_by_order.items())
    ):
        order = orders_by_id.get(order_id)
        if order is None or not order.customer_id:
            continue
        for receipt in attributed_receipts:
            expected_by_customer[order.customer_id] -= to_decimal(receipt.amount_l1)
            customer_refs[order.customer_id].append((EntityType.RECEIPT.value, receipt.id))
            if (receipt.settled_entity_type == EntityType.INVOICE.value
                    and receipt.settled_entity_id):
                customer_refs[order.customer_id].append(
                    (EntityType.INVOICE.value, receipt.settled_entity_id))
    actual_by_customer = defaultdict(lambda: _ZERO)
    unassigned_ar_count = 0
    unassigned_ar_net = _ZERO
    for _move, line in ar_lines:
        if line.partner_type != EntityType.CUSTOMER.value:
            continue
        # partner_id 为 None/0 表示凭证未挂客户主数据（如仅有往来名称文本的快速单据）：
        # 不能静默跳过，计入显式缺口（行数与净额），分客户口径未覆盖部分只由汇总层级核对兜底。
        if not line.partner_id:
            unassigned_ar_count += 1
            unassigned_ar_net += signed_by_side(
                to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
            continue
        actual_by_customer[line.partner_id] += signed_by_side(
            to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
    if unassigned_ar_count:
        # 部分缺口：已挂客户的应收仍逐户比对，这里不声明 categories，
        # 避免把其他客户已复核的差异一并标成未复核
        skipped.append({
            "object": "应收账款分客户核对",
            "reason": (
                f"总账应收有 {unassigned_ar_count} 行未挂客户主数据（partner_id 为空/0），"
                f"净额 {_format_money(unassigned_ar_net)} 元未纳入分客户比对，"
                "仅由总账汇总层级核对；需分客户核对时请补挂客户"
            ),
        })

    related_refs = {
        order.id: (
            [(EntityType.RECEIPT.value, receipt.id)
             for receipt in receipts_by_order.get(order.id, []) + invoice_linked_by_order.get(order.id, [])]
            + [(EntityType.SALE_RETURN.value, ret.id)
               for ret in ctx.sale_returns if ret.original_order_id == order.id]
        ) for order in unknown_orders
    }
    pending_customers, party_unknown = unknown_order_partners(
        order_facts, unknown_orders, order_kind=EntityType.SALE_ORDER.value,
        party_kind=EntityType.CUSTOMER.value, party_attr="customer_id",
        related_refs=related_refs, ledger_lines=ar_lines,
    )
    customer_ids = sorted(set(expected_by_customer) | set(actual_by_customer) | set(pending_customers))
    account_customer_ids = {
        row[0] for row in ctx.db.query(models.Customer.id).filter(
            models.Customer.account_id == ctx.account_id).all()
    }
    customer_scope = (
        "按客户汇总有效销售单、销售退货、直接挂订单收款及经有效销项发票追溯归属的收款净额，"
        "与总账应收分户余额比较"
    )
    for customer_id in sorted(set(customer_ids) | account_customer_ids):
        expected = expected_by_customer[customer_id] if customer_id in expected_by_customer else _ZERO
        actual = actual_by_customer[customer_id] if customer_id in actual_by_customer else _ZERO
        has_difference = abs(expected - actual) > MONEY_TOLERANCE
        customer = ctx.customer(customer_id)
        doc = {
            "kind": EntityType.CUSTOMER.value,
            "kind_label": "客户",
            "id": customer_id,
            "no": customer.name if customer else f"客户 #{customer_id}",
            "found": customer is not None,
            "name": customer.name if customer else None,
            "date": None,
            "status": None,
            "status_label": None,
            "route": "/sales-customers",
            "route_label": f"客户 {customer.name if customer else '#' + str(customer_id)}",
            "lines": [],
        }
        if party_unknown or customer_id in pending_customers:
            pending_refs = ([(EntityType.SALE_ORDER.value, order.id) for order in unknown_orders]
                            if party_unknown else pending_customers[customer_id])
            pending_order_balance(
                order_facts, evidence, items, category="receivable_by_customer", label="分客户应收账款余额",
                doc=doc, actual=actual, scope=customer_scope,
                sources=[(EntityType.CUSTOMER.value, customer_id)] + pending_refs
                        + customer_refs.get(customer_id, []),
            )
            continue
        related_transactions = []
        notes = []
        for mismatch in order_mismatches:
            order = mismatch["order"]
            if mismatch["order_customer_id"] == customer_id:
                related_transactions.append({
                    "kind": EntityType.SALE_ORDER.value, "id": order.id,
                    "no": order.order_no, "date": _iso_date(order.sale_date_l1),
                    "amount": _format_money(mismatch["misattributed"]),
                })
                notes.append(
                    f"销售单 {order.order_no} 原单客户为本客户，应收取凭挂到其他往来对象")
            elif customer_id in mismatch["partner_ids"]:
                related_transactions.append({
                    "kind": EntityType.SALE_ORDER.value, "id": order.id,
                    "no": order.order_no, "date": _iso_date(order.sale_date_l1),
                    "amount": _format_money(mismatch["misattributed"]),
                })
                notes.append(
                    f"销售单 {order.order_no} 应收取凭挂到本客户，原单客户为其他客户")
        if has_difference:
            items.append(_independent_item(
                status=ITEM_DIFFERENCE,
                section=SECTION_FUNDS,
                category="receivable_by_customer",
                category_label="分客户应收账款余额",
                root_cause="receivable_by_customer_mismatch",
                root_cause_label="按该客户销售单、退货与可归属收款推导的应收余额，与总账分户余额不一致",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=doc,
                related_transactions=related_transactions,
                related_vouchers=[],
                expected_value=_format_money(expected),
                actual_value=_format_money(actual),
                difference_amount=_format_money(abs(actual - expected)),
                direction=_direction(expected, actual, higher_is_overstated=True),
                basis=(
                    "按客户汇总有效销售单、销售退货、订单挂账收款及经有效销项发票归属的收款净额，"
                    "与总账应收分户余额比较；负余额为超收挂预收"
                ),
                handling_entry=_handling("分客户应收", [
                    {"label": "查看总账凭证", "route": "/finance/books"},
                    {"label": "查看销售单", "route": "/sales-customers"},
                ]),
                notes=notes,
            ))
        involved_order_mismatch = any(
            mismatch["order_customer_id"] == customer_id
            or customer_id in mismatch["partner_ids"]
            for mismatch in order_mismatches
        )
        if has_difference:
            outcome = EVIDENCE_DIFFERENCE
            reason = "按该客户销售单、退货与可归属收款推导的应收余额，与总账分户余额不一致"
        elif involved_order_mismatch:
            outcome = EVIDENCE_UNCOVERED
            reason = "该客户存在逐单客户归属不符，分户净额相符不能证明明细已核清"
        elif unassigned_ar_count:
            outcome = EVIDENCE_UNCOVERED
            reason = (
                f"总账应收有 {unassigned_ar_count} 行未挂客户主数据，"
                "无法证明该客户不受这些行影响"
            )
        else:
            outcome = EVIDENCE_MATCHED
            reason = "按该客户销售单、退货与可归属收款推导的应收余额与总账分户余额一致"
        evidence.record(
            section=SECTION_FUNDS,
            category="receivable_by_customer",
            source_document=doc,
            outcome=outcome,
            expected=expected,
            actual=actual,
            evidence_identity="independent",
            source_refs=_source_ref_dicts(
                [(EntityType.CUSTOMER.value, customer_id)] + customer_refs.get(customer_id, [])
            ),
            reason=reason,
            scope=customer_scope,
        )

"""应收、应付共用的订单状态、凭证来源和汇总证据规则。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time
from decimal import Decimal
from typing import Optional

import models
from domain.settlement_source import (
    CONFIRMED,
    JournalSource,
    assess_reversal_origin,
    strict_document_ref,
)
from enums import ENUM_LABELS, PaymentStatus
from models_finance import PurchaseReturn, SaleReturn
from operation_result import EntityType
from services.reconciliation_evidence import (
    EVIDENCE_PENDING,
    ObjectEvidenceCollector,
    _aggregate_source_conflicts,
    _source_ref_dicts,
)
from services.reconciliation_format import (
    DIRECTION_OVERSTATED,
    DIRECTION_UNDERSTATED,
    ITEM_DIFFERENCE,
    ITEM_PENDING,
    _format_money,
    _handling,
    _independent_item,
    _ledger_doc,
)
from services.reconciliation_types import SECTION_FUNDS
from services.reconciliation_views import OrderCheckFacts
from services.return_netting import effective_order_total
from services.settlement_status import derive_settlement
from utils import end_of_day, to_decimal

PAYMENT_STATUS_LABELS = ENUM_LABELS["payment_status"]


PAYMENT_STATUS_RANK = {
    PaymentStatus.UNPAID: 0,
    PaymentStatus.PENDING: 0,
    PaymentStatus.PARTIAL: 1,
    PaymentStatus.PAID: 2,
}


def payment_status_item(
    *,
    ctx: OrderCheckFacts,
    order,
    purchase: bool,
    settled: Decimal,
    actual_status: str,
    category: str,
    category_label: str,
    root_cause: str,
    root_cause_label: str,
    doc: dict,
    related_transactions: list,
    entry: dict,
    earliest_date: Optional[str],
) -> Optional[dict]:
    """逐单结算状态核对项：按有效退货净额与累计收付款推导应有状态。

    应有状态统一走 services.settlement_status.derive_settlement（与单据状态写入口同源），
    标签取 enums.ENUM_LABELS["payment_status"]。退货金额无法核对（#477）或单据状态为
    待核时落待核事项（pending_review），不判成已证实差异；状态取值无法识别也不当作未结清。
    """
    total = to_decimal(order.total_price_l1)
    net = effective_order_total(
        ctx.db, ctx.account_id, order, purchase=purchase, gross_total=total,
        as_of=ctx.as_of)
    settled_label = "有效付款净额" if purchase else "有效收款净额"
    total_label = "采购单价税合计" if purchase else "订单价税合计"
    actual_label = PAYMENT_STATUS_LABELS.get(actual_status)
    common = {
        "section": SECTION_FUNDS,
        "category": category,
        "category_label": category_label,
        "ledger": ctx.ledger_view,
        "earliest_date": earliest_date,
        "source_document": doc,
        "related_transactions": related_transactions,
        "related_vouchers": [],
        "difference_amount": None,
        "handling_entry": entry,
    }
    if net["needs_review"]:
        return _independent_item(
            **common,
            root_cause=f"{category}_needs_review",
            root_cause_label="退货金额无法核对，应结总额未知，结算状态待核",
            expected_value=None,
            actual_value=actual_label,
            actual_display=actual_label or "无法识别的状态值",
            direction=None,
            basis=(
                f"{settled_label} {_format_money(settled)} 元；存在无法核对的退货证据"
                f"（{net['review_reason']}），应结总额未知，不推导应有状态"
            ),
            status=ITEM_PENDING,
            notes=["分类待确认：退货金额无法核对，不按原单总额判断结算状态是否一致。"],
        )
    expected_status = derive_settlement(net["effective_total"], settled)["status"]
    if actual_status == PaymentStatus.NEEDS_REVIEW:
        return _independent_item(
            **common,
            root_cause=f"{category}_needs_review",
            root_cause_label="单据结算状态为待核，按当前证据可推导应有状态",
            expected_value=PAYMENT_STATUS_LABELS[expected_status],
            actual_value=actual_label,
            direction=None,
            basis=(
                f"{settled_label} {_format_money(settled)} 元 与{total_label} "
                f"{_format_money(total)} 元扣除有效退货 {_format_money(net['returned_amount'])} 元后的"
                f"应结总额 {_format_money(net['effective_total'])} 元比较，可推导状态为"
                f"{PAYMENT_STATUS_LABELS[expected_status]}"
            ),
            status=ITEM_PENDING,
            notes=["分类待确认：单据状态为待核，按当前退货与收付款证据可推导应有状态，请核实后重算结算状态。"],
        )
    if actual_status not in PAYMENT_STATUS_RANK or actual_label is None:
        return _independent_item(
            **common,
            root_cause=f"{category}_unrecognized_status",
            root_cause_label="单据结算状态取值无法识别，不能确认状态是否一致",
            expected_value=PAYMENT_STATUS_LABELS[expected_status],
            actual_value=None,
            actual_display="无法识别的状态值",
            missing_actual=True,
            direction=None,
            basis=(
                f"{settled_label} {_format_money(settled)} 元 与{total_label} "
                f"{_format_money(total)} 元比较推导状态为 {PAYMENT_STATUS_LABELS[expected_status]}；"
                "单据状态取值不在已知范围内"
            ),
            status=ITEM_PENDING,
            notes=["分类待确认：单据结算状态取值无法识别，请核实数据。"],
        )
    if actual_status == expected_status:
        return None
    if net["returned_amount"] > 0:
        basis = (
            f"{settled_label} {_format_money(settled)} 元 与{total_label} {_format_money(total)} 元"
            f"扣除有效退货 {_format_money(net['returned_amount'])} 元后的应结总额 "
            f"{_format_money(net['effective_total'])} 元比较推导状态"
        )
    else:
        basis = (
            f"{settled_label} {_format_money(settled)} 元 与{total_label} "
            f"{_format_money(total)} 元比较推导状态"
        )
    if not purchase:
        basis += "；超收部分按预收挂账，不视为差异"
    expected_rank = PAYMENT_STATUS_RANK[expected_status]
    actual_rank = PAYMENT_STATUS_RANK[actual_status]
    return _independent_item(
        status=ITEM_DIFFERENCE,
        **common,
        root_cause=root_cause,
        root_cause_label=root_cause_label,
        expected_value=PAYMENT_STATUS_LABELS[expected_status],
        actual_value=actual_label,
        direction=(
            DIRECTION_OVERSTATED if actual_rank > expected_rank else DIRECTION_UNDERSTATED
        ),
        basis=basis,
    )


def has_post_cutoff_activity(ctx: OrderCheckFacts, order_kind: str, order_id: int) -> bool:
    """截止日之后是否还有该单的收付款、退货或核销记录（#493）。

    单据的结算状态是当前值，不能拿今天的状态回填历史；截止日后仍有收付款或退货时，
    当前状态无法还原为截止日状态，只能列入跳过清单标未复核，不静默跳过也不误判差异。
    """
    if ctx.as_of is None:
        return False
    db = ctx.db
    cutoff_dt = end_of_day(datetime.combine(ctx.as_of, time.min))
    if order_kind == "sale":
        direct = db.query(models.Receipt.id).filter(
            models.Receipt.account_id == ctx.account_id,
            models.Receipt.settled_entity_type == EntityType.SALE_ORDER.value,
            models.Receipt.settled_entity_id == order_id,
            models.Receipt.receipt_date_l1 > cutoff_dt,
        ).first()
        if direct is not None:
            return True
        invoice_ids = [
            row[0] for row in db.query(models.Invoice.id).filter(
                models.Invoice.account_id == ctx.account_id,
                models.Invoice.related_order_type == EntityType.SALE_ORDER.value,
                models.Invoice.related_order_id == order_id,
            ).all()
        ]
        if invoice_ids:
            via_invoice = db.query(models.Receipt.id).filter(
                models.Receipt.account_id == ctx.account_id,
                models.Receipt.settled_entity_type == EntityType.INVOICE.value,
                models.Receipt.settled_entity_id.in_(invoice_ids),
                models.Receipt.receipt_date_l1 > cutoff_dt,
            ).first()
            if via_invoice is not None:
                return True
        order_type = EntityType.SALE_ORDER.value
    else:
        later_payment = db.query(models.Payment.id).filter(
            models.Payment.account_id == ctx.account_id,
            models.Payment.settled_entity_type == EntityType.PURCHASE_ORDER.value,
            models.Payment.settled_entity_id == order_id,
            models.Payment.payment_date_l1 > cutoff_dt,
        ).first()
        if later_payment is not None:
            return True
        order_type = EntityType.PURCHASE_ORDER.value
    allocation = db.query(models.ReturnAllocation.id).filter(
        models.ReturnAllocation.account_id == ctx.account_id,
        models.ReturnAllocation.order_type == order_type,
        models.ReturnAllocation.order_id == order_id,
        models.ReturnAllocation.return_date > ctx.as_of,
    ).first()
    if allocation is not None:
        return True
    if ctx.ledger_id is None:
        return False
    return_model = PurchaseReturn if order_kind == "purchase" else SaleReturn
    later_return = db.query(return_model.id).filter(
        return_model.ledger_id == ctx.ledger_id,
        return_model.original_order_id == order_id,
        return_model.return_date_l1 > cutoff_dt,
    ).first()
    return later_return is not None


def record_aggregate_balance(ctx: OrderCheckFacts, evidence: ObjectEvidenceCollector, items: list, *, category: str,
                              expected: Decimal, actual: Decimal, difference_item,
                              sources: list, scope: str, balance_scope: str,
                              source_complete: bool = True) -> None:
    """保留精确的分项相符证据；期间总额相等不是不同原单抵消的核清依据。"""
    if difference_item is not None:
        difference_item["balance_scope"] = balance_scope
        outcome, reason = "difference", "当前独立范围存在差异"
    elif not source_complete or _aggregate_source_conflicts(items, sources):
        outcome, reason = "uncovered", "该范围存在未核原单或有效凭证差异；不得用汇总抵消销案"
    elif expected != actual:
        outcome, reason = "uncovered", "汇总差异在显示容差内，未取得严格相符证据"
    else:
        outcome, reason = "matched", "同所属账套、同原单定义和同范围分别取数，相符"
    evidence.record(
        section=SECTION_FUNDS, category=category,
        source_document=_ledger_doc(ctx.ledger_id, ctx.account),
        outcome=outcome, expected=expected, actual=actual,
        evidence_identity="independent", scope=scope, balance_scope=balance_scope,
        source_refs=_source_ref_dicts(sources), reason=reason,
    )


def pending_order_balance(ctx: OrderCheckFacts, evidence: ObjectEvidenceCollector, items: list, *, category: str, label: str,
                           doc: dict, actual: Decimal, sources: list, scope: str,
                           balance_scope: str | None = None) -> None:
    reason = "存在原订单状态待核，不能确定该范围应有往来余额，不以现有凭证倒推"
    actual_text = _format_money(actual)
    item = _independent_item(
        section=SECTION_FUNDS, category=category, category_label=label,
        root_cause="order_status_unverified", root_cause_label=reason,
        ledger=ctx.ledger_view, earliest_date=None, source_document=doc,
        related_transactions=[], related_vouchers=[],
        expected_value=None, actual_value=actual_text, difference_amount=None,
        direction=None, basis=scope,
        handling_entry=_handling(label, [{"label": "查看总账凭证", "route": "/finance/books"}]),
        status=ITEM_PENDING,
    )
    if balance_scope is not None:
        item["balance_scope"] = balance_scope
    items.append(item)
    evidence.record(
        section=SECTION_FUNDS, category=category, source_document=doc,
        outcome=EVIDENCE_PENDING, actual=actual, scope=scope,
        balance_scope=balance_scope, source_refs=_source_ref_dicts(sources),
        reason=reason,
    )


def unknown_order_partners(ctx: OrderCheckFacts, orders: list, *, order_kind: str,
                            party_kind: str, party_attr: str, related_refs: dict,
                            ledger_lines: list) -> tuple[dict, bool]:
    """Both original and actual same-ledger partner references define the affected range."""
    result = defaultdict(list)
    unassigned = False
    ref_orders = defaultdict(list)
    for order in orders:
        key = (order_kind, order.id)
        party_id = getattr(order, party_attr)
        if party_id:
            result[party_id].append(key)
        else:
            unassigned = True
        for ref in [key] + related_refs.get(order.id, []):
            ref_orders[ref].append(key)
    for move, line in ledger_lines:
        ref = (move.source_type, move.source_id)
        if move.source_type == EntityType.REVERSE_ENTRY.value:
            original = ctx.moves_by_id.get(move.reversed_entry_id)
            fact = assess_reversal_origin(
                ctx.ledger_id, journal_source(move),
                journal_source(original) if original is not None else None,
            )
            if fact.status == CONFIRMED:
                ref = (fact.original_source.source_type, fact.original_source.source_id)
        if ref not in ref_orders:
            continue
        if line.partner_type == party_kind and line.partner_id:
            result[line.partner_id].extend(ref_orders[ref])
        else:
            unassigned = True
    return result, unassigned


def journal_source(move) -> JournalSource:
    return JournalSource(
        ledger_id=move.ledger_id, move_id=move.id,
        source=strict_document_ref(move.source_type, move.source_id),
        business_date=move.date_l1, is_reversal=bool(move.is_reversal),
        state=move.state, reversed_entry_id=move.reversed_entry_id,
    )

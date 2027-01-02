"""核对收付款原单、结算对象及其凭证往来归属。"""
from __future__ import annotations

from collections import defaultdict

from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE
from operation_result import EntityType
from domain.settlement_source import (
    BASIS_BUSINESS_DATE_FIFO,
    BASIS_LINKED_SALE_ORDER,
)
from services.reconciliation_evidence import (
    EVIDENCE_DIFFERENCE,
    EVIDENCE_MATCHED,
    EVIDENCE_UNCOVERED,
    ObjectEvidenceCollector,
    _source_ref_dicts,
)
from services.reconciliation_format import (
    _ZERO,
    ITEM_DIFFERENCE,
    _format_money,
    _handling,
    _independent_item,
    _partner_label,
    _payment_doc,
    _receipt_doc,
)
from services.reconciliation_types import SECTION_FUNDS
from services.reconciliation_views import SettlementCheckFacts
from utils import to_decimal


def check_cash_voucher_partner(ctx: SettlementCheckFacts, evidence: ObjectEvidenceCollector, items: list, *, order, cash, receipt: bool, mirror) -> None:
    """原单客商与收付款凭证独立比较，不以核销对象相符代替凭证客商相符。

    正向款项按应收贷方/应付借方逐行核对，合法预收预付或未分配仍可独立核对。
    红冲只认截止日前关联原凭证、同往来对象借贷等额对冲；单独冲红没有业务镜像
    或新的相符凭证时，不足以解除既有错账。未知客商不由金额、核销或名称猜测。
    """
    amount = to_decimal(cash.amount_l1)
    if ctx.ledger_id is None or amount <= _ZERO:
        return
    if receipt:
        doc, code, side = _receipt_doc(cash), ACCOUNTS_RECEIVABLE, "credit"
        order_kind, partner_type, partner_id = EntityType.SALE_ORDER.value, EntityType.CUSTOMER.value, order.customer_id
        withholding = _ZERO
    else:
        doc, code, side = _payment_doc(cash), ACCOUNTS_PAYABLE, "debit"
        order_kind, partner_type, partner_id = EntityType.PURCHASE_ORDER.value, EntityType.SUPPLIER.value, order.supplier_id
        withholding = to_decimal(cash.withholding_tax_amount_l1)
    cash_kind = doc["kind"]
    key = (cash_kind, cash.id)
    party = (partner_type, partner_id)
    pairs = [key, (order_kind, order.id), party]
    if receipt and cash.settled_entity_type == EntityType.INVOICE.value:
        pairs.append((EntityType.INVOICE.value, cash.settled_entity_id))
    original_amount = amount + withholding
    scope = "按原单客商和截止日前收付款生效结算科目分录独立核对，并按原凭证逐往来对象复核冲红"
    if partner_id is None:
        evidence.record(
            section=SECTION_FUNDS, category="settlement_voucher_partner", source_document=doc,
            outcome=EVIDENCE_UNCOVERED, expected=original_amount, source_refs=_source_ref_dicts(pairs),
            reason="原单缺少明确客商编号，不以核销、名称或余额猜测归属", scope=scope,
        )
        return

    def side_amount(line):
        return to_decimal(line.credit_l2 if side == "credit" else line.debit_l2)

    def signed_amount(line):
        return side_amount(line) - to_decimal(line.debit_l2 if side == "credit" else line.credit_l2)

    def settlement_lines(move):
        return [line for line in ctx.lines_by_move.get(move.id, [])
                if ctx.account_codes.get(line.ledger_account_id) == code]

    original_moves = ctx.originals_by_source.get(key, [])
    effective_moves = ctx.effective_originals(*key)
    lines = ctx.effective_settlement_lines(*key, code, side)
    actual = sum((side_amount(line) for line in lines
                  if (line.partner_type, line.partner_id) == party), _ZERO)
    wrong_lines = [line for line in lines if (line.partner_type, line.partner_id) != party]
    misplaced = sum((abs(side_amount(line)) for line in wrong_lines), _ZERO)
    wrong_parties = {(line.partner_type, line.partner_id) for line in wrong_lines}
    reversal_residual = _ZERO
    reversal_details = []
    refs = {move.id: move for move in original_moves}
    complete_original = any(
        sum((side_amount(line) for line in settlement_lines(move)), _ZERO) == original_amount
        for move in original_moves
    )

    for original in original_moves:
        reversals = ctx.reversals_by_original.get(original.id, [])
        if not reversals:
            continue
        # 正红两端按身份分别求净额，不能让不同客商等额串户相抵。
        balances = defaultdict(lambda: _ZERO)
        refs.update((move.id, move) for move in reversals)
        for move in [original, *reversals]:
            for line in settlement_lines(move):
                balances[(line.partner_type, line.partner_id)] += signed_amount(line)
        residual = {p: value for p, value in balances.items() if value != _ZERO}
        if residual:
            reversal_residual += max(
                sum((v for v in residual.values() if v > _ZERO), _ZERO),
                sum((-v for v in residual.values() if v < _ZERO), _ZERO),
            )
            wrong_parties.update(residual)
            reversal_details.append(f"原凭证 #{original.id} 未按往来对象等额对冲")

    exact_mirror = bool(
        mirror is not None
        and to_decimal(mirror.amount_l1) == -amount
        and mirror.settled_entity_type == cash.settled_entity_type
        and mirror.settled_entity_id == cash.settled_entity_id
        and (receipt or to_decimal(mirror.withholding_tax_amount_l1) == -withholding)
    )
    if exact_mirror:
        pairs.append((cash_kind, mirror.id))
    expected = _ZERO if exact_mirror else original_amount
    if misplaced or reversal_residual:
        outcome = EVIDENCE_DIFFERENCE
        reason = "收付款凭证的结算往来对象与原单不一致或冲红未按原对象等额对冲"
        expected_label = _partner_label(*party)
        actual_labels = "、".join(sorted(_partner_label(*p) for p in wrong_parties))
        detail = "；".join(reversal_details)
        items.append(_independent_item(
            status=ITEM_DIFFERENCE,
            section=SECTION_FUNDS, category="settlement_voucher_partner",
            category_label="收付款凭证往来对象", root_cause="settlement_voucher_partner_mismatch",
            root_cause_label=reason, ledger=ctx.ledger_view, earliest_date=doc["date"],
            source_document=doc, related_transactions=[],
            related_vouchers=ctx.voucher_views(list(refs.values())),
            expected_value=expected_label, actual_value=actual_labels,
            difference_amount=_format_money(misplaced + reversal_residual), direction=None,
            basis=(f"{doc['no']} 根据原{ '销售单' if receipt else '采购单' } #{order.id} 确定往来对象为"
                   f"{expected_label}，与该款项生效结算分录逐行比较；实际差异对象为{actual_labels}"
                   + (f"；{detail}" if detail else "") + "。不按核销链接或分户总额相抵。"),
            handling_entry=_handling(doc["kind_label"], [
                {"label": doc["route_label"], "route": doc["route"]},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
        ))
    elif exact_mirror and not effective_moves and complete_original:
        outcome, reason = EVIDENCE_MATCHED, "业务镜像与各原凭证同往来对象等额冲红，原款项已无生效分录"
    elif mirror is None and lines and actual == expected:
        outcome, reason = EVIDENCE_MATCHED, "收付款生效结算分录的全部金额及客商与原单一致"
    else:
        outcome, reason = EVIDENCE_UNCOVERED, "缺少完整生效凭证或完整业务冲红依据，不能确认该款项客商"
    evidence.record(
        section=SECTION_FUNDS, category="settlement_voucher_partner", source_document=doc,
        outcome=outcome, expected=expected, actual=actual if original_moves else None,
        source_refs=_source_ref_dicts(pairs), reason=reason, scope=scope,
    )

def check_settlement_target(ctx: SettlementCheckFacts, evidence: ObjectEvidenceCollector, items: list, *, order, cash, receipt: bool) -> None:
    """比较指定单据与实际核销的对方凭证。未分配的预收、预付不推定为错单。"""
    if ctx.ledger_id is None or to_decimal(cash.amount_l1) <= _ZERO:
        return
    if receipt:
        doc = _receipt_doc(cash)
        code, side = ACCOUNTS_RECEIVABLE, "credit"
        order_kind, label = EntityType.SALE_ORDER.value, "销售单"
        expected = to_decimal(cash.amount_l1)
    else:
        doc = _payment_doc(cash)
        code, side = ACCOUNTS_PAYABLE, "debit"
        order_kind, label = EntityType.PURCHASE_ORDER.value, "采购单"
        expected = to_decimal(cash.amount_l1) + to_decimal(cash.withholding_tax_amount_l1)
    cash_kind = doc["kind"]
    target = (order_kind, order.id)
    cash_moves = ctx.effective_originals(cash_kind, cash.id)
    pairs = [(cash_kind, cash.id), target]
    if receipt and cash.settled_entity_type == EntityType.INVOICE.value:
        pairs.append((EntityType.INVOICE.value, cash.settled_entity_id))
    refs = {move.id: move for move in cash_moves}
    allocated = _ZERO
    misplaced = _ZERO
    wrong = set()
    links = [
        link for line in ctx.effective_settlement_lines(cash_kind, cash.id, code, side)
        for link in ctx.cash_matches.get(line.id, ())
    ]
    plans = {
        confirmation[0] for move, amount, confirmation in links
        if confirmation and confirmation[1] == BASIS_LINKED_SALE_ORDER
        and (move.source_type, move.source_id) == target
    }
    for move, amount, confirmation in links:
        allocated += amount
        refs[move.id] = move
        source = (move.source_type, move.source_id)
        pairs.append(source)
        authorized = (confirmation and confirmation[0] in plans
                      and confirmation[1] == BASIS_BUSINESS_DATE_FIFO)
        if source != target and not authorized:
            misplaced += amount
            wrong.add(source)

    scope = f"按本账本截止日内的生效凭证及核销行，逐笔比较指定{label}与实际核销来源"
    if wrong:
        outcome = EVIDENCE_DIFFERENCE
        reason = f"{doc['kind_label']}指定的{label}与实际核销来源不一致"
        actual = "、".join(sorted(
            "凭证来源不完整" if not kind or ident is None else
            f"{label} #{ident}" if kind == order_kind else f"凭证来源 {kind} #{ident}"
            for kind, ident in wrong
        ))
        intended = f"{label} #{order.id}"
        items.append(_independent_item(
            status=ITEM_DIFFERENCE,
            section=SECTION_FUNDS, category="settlement_target",
            category_label="收付款核销对象", root_cause="settlement_target_mismatch",
            root_cause_label=reason, ledger=ctx.ledger_view, earliest_date=doc["date"],
            source_document=doc, related_transactions=[],
            related_vouchers=ctx.voucher_views(list(refs.values())),
            expected_value=intended, actual_value=actual,
            difference_amount=_format_money(misplaced), direction=None,
            basis=(f"{doc['no']} 指定{intended}，其中 {_format_money(misplaced)} 元实际核销到"
                   f"{actual}。按凭证分录与核销记录逐笔追溯，不按往来余额抵消。"),
            handling_entry=_handling(doc["kind_label"], [
                {"label": doc["route_label"], "route": doc["route"]},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
        ))
    elif allocated == expected:
        outcome, reason = EVIDENCE_MATCHED, "全部核销金额均指向指定原单或同一方案逐笔确认的顺延订单"
    else:
        outcome, reason = EVIDENCE_UNCOVERED, "核销记录不足以确认整笔款项的对应关系"

    evidence.record(
        section=SECTION_FUNDS, category="settlement_target", source_document=doc,
        outcome=outcome, expected=expected, actual=allocated - misplaced if allocated > _ZERO else None,
        source_refs=_source_ref_dicts(pairs), reason=reason, scope=scope,
    )

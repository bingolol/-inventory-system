"""逐笔核对收付款、现金流水、银行来源与往来对象；不处理汇总余额。"""
from __future__ import annotations

from decimal import Decimal

from account_codes import ACCOUNTS_RECEIVABLE
from enums import RelatedDocumentKind, TransactionType
from operation_result import EntityType
from services.reconciliation_format import (
    _ZERO,
    DIRECTION_OVERSTATED,
    DIRECTION_UNDERSTATED,
    ITEM_DIFFERENCE,
    _difference_item,
    _format_money,
    _handling,
    _independent_item,
    _iso_date,
    _payment_doc,
    _receipt_doc,
)
from services.reconciliation_types import SECTION_FUNDS
from services.reconciliation_views import CashCheckFacts
from utils import to_decimal
from utils.price import MONEY_TOLERANCE


def check_bank_flow(ctx: CashCheckFacts, *, doc, expected_type: str, expected_amount: Decimal,
                     source_kind: str, category: str, category_label: str, root_cause: str,
                     root_cause_label: str, entry: dict, items: list, basis: str) -> None:
    bank_account_id = doc.bank_account_id
    tx_id = doc.bank_transaction_id
    doc_view = _receipt_doc(doc) if source_kind == EntityType.RECEIPT.value else _payment_doc(doc)
    if bank_account_id is None:
        if tx_id is not None:
            tx = ctx.bank_tx_by_id.get(tx_id)
            items.append(_independent_item(
                status=ITEM_DIFFERENCE,
                section=SECTION_FUNDS,
                category=category,
                category_label=category_label,
                root_cause=root_cause,
                root_cause_label=root_cause_label,
                ledger=ctx.ledger_view,
                earliest_date=doc_view["date"],
                source_document=doc_view,
                related_transactions=[{
                    "kind": RelatedDocumentKind.BANK_TRANSACTION, "id": tx_id,
                    "found": tx is not None,
                    "amount": _format_money(tx.amount_l1) if tx else None,
                }],
                related_vouchers=[],
                expected_value=None,
                actual_value=_format_money(tx.amount_l1) if tx else None,
                actual_display=(
                    f"{tx.transaction_type} {_format_money(tx.amount_l1)}" if tx else "未找到"
                ),
                difference_amount=None,
                direction=DIRECTION_OVERSTATED,
                basis=basis,
                handling_entry=entry,
            ))
        return
    if tx_id is None:
        items.append(_independent_item(
            status=ITEM_DIFFERENCE,
            section=SECTION_FUNDS,
            category=category,
            category_label=category_label,
            root_cause=root_cause,
            root_cause_label=root_cause_label,
            ledger=ctx.ledger_view,
            earliest_date=doc_view["date"],
            source_document=doc_view,
            related_transactions=[],
            related_vouchers=[],
            expected_value=f"{expected_type} {_format_money(expected_amount)}",
            actual_value=None,
            actual_display="未找到",
            missing_actual=True,
            difference_amount=None,
            direction=DIRECTION_UNDERSTATED,
            basis=basis,
            handling_entry=entry,
        ))
        return
    tx = ctx.bank_tx_by_id.get(tx_id)
    if tx is None:
        items.append(_independent_item(
            status=ITEM_DIFFERENCE,
            section=SECTION_FUNDS,
            category=category,
            category_label=category_label,
            root_cause=root_cause,
            root_cause_label=root_cause_label,
            ledger=ctx.ledger_view,
            earliest_date=doc_view["date"],
            source_document=doc_view,
            related_transactions=[],
            related_vouchers=[],
            expected_value=f"{expected_type} {_format_money(expected_amount)}",
            actual_value=None,
            actual_display="未找到",
            missing_actual=True,
            difference_amount=None,
            direction=DIRECTION_UNDERSTATED,
            basis=basis,
            handling_entry=entry,
        ))
        return
    problems = []
    if tx.bank_account_id != bank_account_id:
        problems.append("银行账户不一致")
    if tx.transaction_type != expected_type:
        problems.append("资金方向不一致")
    if abs(to_decimal(tx.amount_l1) - expected_amount) > MONEY_TOLERANCE:
        problems.append("金额不一致")
    if tx.source_type != source_kind or tx.source_id != doc.id:
        problems.append("流水来源未指向本单据")
    if not problems:
        return
    actual_amount = to_decimal(tx.amount_l1)
    direction = (
        DIRECTION_OVERSTATED if actual_amount >= expected_amount else DIRECTION_UNDERSTATED
    )
    items.append(_independent_item(
        status=ITEM_DIFFERENCE,
        section=SECTION_FUNDS,
        category=category,
        category_label=category_label,
        root_cause=root_cause,
        root_cause_label=root_cause_label,
        ledger=ctx.ledger_view,
        earliest_date=doc_view["date"],
        source_document=doc_view,
        related_transactions=[{
            "kind": RelatedDocumentKind.BANK_TRANSACTION,
            "id": tx.id,
            "date": _iso_date(tx.transaction_date_l1),
            "transaction_type": tx.transaction_type,
            "amount": _format_money(tx.amount_l1),
            "bank_account_id": tx.bank_account_id,
            "source_type": tx.source_type,
            "source_id": tx.source_id,
        }],
        related_vouchers=[],
        expected_value=f"{expected_type} {_format_money(expected_amount)}",
        actual_value=f"{tx.transaction_type} {_format_money(tx.amount_l1)}",
        difference_amount=_format_money(abs(actual_amount - expected_amount)),
        direction=direction,
        basis=basis,
        handling_entry=entry,
        notes=problems,
    ))






def check_cash_documents(ctx: CashCheckFacts, items: list):
    # ── 收款逐笔：凭证 + 银行流水 ──
    mirror_of_receipt = {}
    for receipt in ctx.receipts:
        amount = to_decimal(receipt.amount_l1)
        desc = receipt.description or ""
        if amount < 0 and desc.startswith("冲销收款 #"):
            try:
                original_id = int(desc.split("#", 1)[1].strip())
            except (TypeError, ValueError):
                original_id = None
            if original_id is not None:
                mirror_of_receipt[original_id] = receipt

    for receipt in ctx.receipts:
        amount = to_decimal(receipt.amount_l1)
        is_mirror = amount < 0
        has_mirror = (not is_mirror) and receipt.id in mirror_of_receipt
        doc_view = _receipt_doc(receipt)
        entry = _handling("收款记录", [
            {"label": f"查看收款 #{receipt.id}", "route": "/funds/transactions"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        if ctx.ledger_id is not None:
            expected_voucher = _ZERO if (is_mirror or has_mirror) else amount
            actual_voucher = ctx.effective_settlement(
                EntityType.RECEIPT.value, receipt.id, ACCOUNTS_RECEIVABLE, "credit")
            if has_mirror:
                root_cause = "receipt_voucher_active_after_reversal"
                root_cause_label = "收款已冲销（存在红冲记录），但原收款凭证仍生效"
                basis = (
                    f"收款 #{receipt.id} 存在红冲记录（金额 {_format_money(receipt.amount_l1)} 元），"
                    "原凭证应已被反向，应收贷方生效金额应为 0"
                )
            elif is_mirror:
                root_cause = "receipt_mirror_voucher_unexpected"
                root_cause_label = "红冲镜像收款不应单独生成凭证"
                basis = "红冲镜像记录只冲资金流水与原凭证，不单独过账"
            else:
                root_cause = "receipt_voucher_amount_mismatch"
                root_cause_label = "按收款金额推导的生效凭证金额，与应收贷方分录不一致"
                basis = (
                    f"依据收款 #{receipt.id} 金额 {_format_money(amount)} 元，"
                    "与按来源生效的收款凭证（应收贷方）比较"
                )
            voucher_item = _difference_item(
                kind="money", expected=expected_voucher,
                actual=actual_voucher,
                higher_is_overstated=True,
                section=SECTION_FUNDS,
                category="receipt_voucher",
                category_label="收款生效凭证金额",
                root_cause=root_cause,
                root_cause_label=root_cause_label,
                ledger=ctx.ledger_view,
                earliest_date=doc_view["date"],
                source_document=doc_view,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.originals_by_source.get((EntityType.RECEIPT.value, receipt.id), [])),
                basis=basis,
                handling_entry=entry,
            )
            if voucher_item is not None:
                items.append(voucher_item)

        if is_mirror:
            expected_type = TransactionType.OUTFLOW
            expected_amount = abs(amount)
        else:
            expected_type = TransactionType.INFLOW
            expected_amount = amount
        check_bank_flow(
            ctx, doc=receipt, expected_type=expected_type, expected_amount=expected_amount,
            source_kind=EntityType.RECEIPT.value,
            category="receipt_bank_flow",
            category_label="收款资金流水",
            root_cause="receipt_bank_flow_mismatch",
            root_cause_label="按收款记录推导的资金流水方向/金额/账户，与实际银行流水不一致",
            entry=entry, items=items,
            basis=f"依据收款 #{receipt.id}（金额 {_format_money(amount)} 元）核对对应银行流水的账户、方向、金额与来源指向",
        )

    # ── 付款逐笔：凭证 + 银行流水 ──
    mirror_of_payment = {}
    for payment in ctx.payments:
        amount = to_decimal(payment.amount_l1)
        desc = payment.description or ""
        if amount < 0 and desc.startswith("冲销付款 #"):
            try:
                original_id = int(desc.split("#", 1)[1].strip())
            except (TypeError, ValueError):
                original_id = None
            if original_id is not None:
                mirror_of_payment[original_id] = payment

    for payment in ctx.payments:
        amount = to_decimal(payment.amount_l1)
        withholding = to_decimal(payment.withholding_tax_amount_l1)
        is_mirror = amount < 0
        has_mirror = (not is_mirror) and payment.id in mirror_of_payment
        doc_view = _payment_doc(payment)
        entry = _handling("付款记录", [
            {"label": f"查看付款 #{payment.id}", "route": "/funds/transactions"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        if ctx.ledger_id is not None:
            if is_mirror or has_mirror:
                expected_voucher = _ZERO
            else:
                expected_voucher = amount + withholding
            actual_voucher = ctx.effective_debit_total(EntityType.PAYMENT.value, payment.id)
            if has_mirror:
                root_cause = "payment_voucher_active_after_reversal"
                root_cause_label = "付款已冲销（存在红冲记录），但原付款凭证仍生效"
                basis = (
                    f"付款 #{payment.id} 存在红冲记录，原凭证应已被反向，生效借方金额应为 0"
                )
            elif is_mirror:
                root_cause = "payment_mirror_voucher_unexpected"
                root_cause_label = "红冲镜像付款不应单独生成凭证"
                basis = "红冲镜像记录只冲资金流水与原凭证，不单独过账"
            else:
                root_cause = "payment_voucher_amount_mismatch"
                root_cause_label = "按付款金额与代扣个税推导的生效凭证金额，与借方分录不一致"
                basis = (
                    f"依据付款 #{payment.id} 金额 {_format_money(amount)} 元"
                    + (f" + 代扣个税 {_format_money(withholding)} 元" if withholding != 0 else "")
                    + "，与按来源生效的付款凭证借方合计比较"
                )
            voucher_item = _difference_item(
                kind="money", expected=expected_voucher,
                actual=actual_voucher,
                higher_is_overstated=True,
                section=SECTION_FUNDS,
                category="payment_voucher",
                category_label="付款生效凭证金额",
                root_cause=root_cause,
                root_cause_label=root_cause_label,
                ledger=ctx.ledger_view,
                earliest_date=doc_view["date"],
                source_document=doc_view,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.originals_by_source.get((EntityType.PAYMENT.value, payment.id), [])),
                basis=basis,
                handling_entry=entry,
            )
            if voucher_item is not None:
                items.append(voucher_item)

        if is_mirror:
            expected_type = TransactionType.INFLOW
            expected_amount = abs(amount)
        else:
            expected_type = TransactionType.OUTFLOW
            expected_amount = amount
        check_bank_flow(
            ctx, doc=payment, expected_type=expected_type, expected_amount=expected_amount,
            source_kind=EntityType.PAYMENT.value,
            category="payment_bank_flow",
            category_label="付款资金流水",
            root_cause="payment_bank_flow_mismatch",
            root_cause_label="按付款记录推导的资金流水方向/金额/账户，与实际银行流水不一致",
            entry=entry, items=items,
            basis=f"依据付款 #{payment.id}（金额 {_format_money(amount)} 元）核对对应银行流水的账户、方向、金额与来源指向",
        )

    # ── 现金流水逐笔凭证 ──
    for flow in ctx.cash_flows:
        amount = to_decimal(flow.amount_l1)
        flow_doc = {
            "kind": EntityType.CASH_FLOW.value,
            "kind_label": "现金流水",
            "id": flow.id,
            "no": f"现金流水 #{flow.id}",
            "found": True,
            "date": _iso_date(flow.transaction_date_l1),
            "status": None,
            "status_label": None,
            "route": "/cash-flows",
            "route_label": f"现金流水 #{flow.id}",
            "lines": [],
        }
        entry = _handling("现金流水", [
            {"label": f"查看现金流水 #{flow.id}", "route": "/cash-flows"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        if ctx.ledger_id is not None:
            expected_voucher = _ZERO if flow.is_reversed else amount
            actual_voucher = ctx.effective_debit_total(EntityType.CASH_FLOW.value, flow.id)
            if flow.is_reversed:
                flow_root_cause = "cash_flow_voucher_active_after_reversal"
                flow_root_cause_label = "现金流水已冲红（存在红冲记录），但原凭证仍生效"
            else:
                flow_root_cause = "cash_flow_voucher_mismatch"
                flow_root_cause_label = "按现金流水金额与冲红状态推导的生效凭证金额，与实际分录不一致"
            flow_item = _difference_item(
                kind="money", expected=expected_voucher,
                actual=actual_voucher,
                higher_is_overstated=True,
                section=SECTION_FUNDS,
                category="cash_flow_voucher",
                category_label="现金流水生效凭证金额",
                root_cause=flow_root_cause,
                root_cause_label=flow_root_cause_label,
                ledger=ctx.ledger_view,
                earliest_date=flow_doc["date"],
                source_document=flow_doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.originals_by_source.get((EntityType.CASH_FLOW.value, flow.id), [])),
                basis=(
                    f"依据现金流水 #{flow.id} 金额 {_format_money(amount)} 元"
                    f"（{'已冲红' if flow.is_reversed else '有效'}），与按来源生效的凭证借方合计比较"
                ),
                handling_entry=entry,
            )
            if flow_item is not None:
                items.append(flow_item)

    return mirror_of_receipt, mirror_of_payment

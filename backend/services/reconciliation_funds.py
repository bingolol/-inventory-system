"""资金核对编排。业务规则由收付款、银行余额、应收、应付各自负责。"""
from __future__ import annotations

from typing import Mapping

from services.reconciliation_bank_balances import check_bank_balances
from services.reconciliation_cash_checks import check_cash_documents
from services.reconciliation_evidence import ObjectEvidenceCollector
from services.reconciliation_facts import ReconciliationFacts
from services.reconciliation_format import _item_summary, _section_status
from services.reconciliation_payables import check_payables
from services.reconciliation_receivables import check_receivables
from services.reconciliation_types import (
    SECTION_FUNDS,
    SECTION_LABELS,
    SectionCheckResult,
)
from services.reconciliation_views import (
    BankBalanceFacts,
    CashCheckFacts,
    OrderCheckFacts,
    PayableCheckFacts,
    ReceivableCheckFacts,
    SettlementCheckFacts,
)


def check_funds(ctx: ReconciliationFacts, *, purchase_return_coverage: Mapping[int, str]) -> SectionCheckResult:
    evidence = ObjectEvidenceCollector(account_id=ctx.account_id, ledger_id=ctx.ledger_id, as_of=ctx.as_of)
    items, skipped = [], []
    receipt_mirrors, payment_mirrors = check_cash_documents(CashCheckFacts.from_facts(ctx), items)
    settlement_facts = SettlementCheckFacts.from_facts(ctx)
    order_facts = OrderCheckFacts.from_facts(ctx)
    bank_book = check_bank_balances(BankBalanceFacts.from_facts(ctx), evidence, items, skipped)
    check_receivables(ReceivableCheckFacts.from_facts(ctx), evidence, items, skipped, receipt_mirrors,
                      settlement_facts=settlement_facts, order_facts=order_facts)
    check_payables(PayableCheckFacts.from_facts(ctx), evidence, items, skipped, payment_mirrors,
                   settlement_facts=settlement_facts, order_facts=order_facts,
                   purchase_return_coverage=purchase_return_coverage)
    section = {
        "key": SECTION_FUNDS,
        "label": SECTION_LABELS[SECTION_FUNDS],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "bank_book_evidence": bank_book,
        "coverage": {
            "scanned": {
                "receipts": len(ctx.receipts),
                "payments": len(ctx.payments),
                "bank_accounts": len(ctx.bank_accounts),
                "bank_transactions": len(ctx.bank_transactions),
                "cash_flow_transactions": len(ctx.cash_flows),
            },
            "skipped": skipped,
            "checked_categories": [
                "settlement_target", "settlement_voucher_partner", "receipt_voucher", "receipt_bank_flow", "payment_voucher",
                "payment_bank_flow", "cash_flow_voucher", "bank_account_balance", "bank_account_book_movement", "bank_fee_source",
                "gl_bank_balance", "gl_cash_balance", "sale_order_payment_status",
                "gl_receivable_balance", "receivable_by_customer",
                "purchase_order_payment_status", "gl_payable_balance",
                "payable_by_supplier",
            ],
            "note": (
                "逐笔核对收付、冲销、资金流水与凭证；银行分户与全账1002分别核对，未分配来源显式待核；"
                "超收挂预收、跨月未结清等正常业务不误拦。"
            ),
        },
    }
    return SectionCheckResult(section=section, object_evidence=evidence.rows)

"""Shared object-evidence identity and a pure final cross-domain conflict check.

Each domain owns its collector. No persistent or business-calculation state is
stored here; final aggregation retains the original anti-offset rules.
"""
from datetime import date
from decimal import Decimal
from typing import Optional, Sequence

from services.reconciliation_format import (
    ITEM_DIFFERENCE, ITEM_PENDING, _format_money, _object_key,
)
from source_ref import SourceRef


# 内部对象级核对结论：相符 / 差异 / 待核 / 未覆盖 / 冲突 / 读取失败
EVIDENCE_MATCHED = "matched"
EVIDENCE_DIFFERENCE = "difference"
EVIDENCE_PENDING = "pending"
EVIDENCE_UNCOVERED = "uncovered"
EVIDENCE_CONFLICT = "conflict"
EVIDENCE_READ_FAILURE = "read_failure"


def _evidence_value(value):
    """对象级证据里的金额统一按两位小数字符串，缺失保留空值。"""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return _format_money(value)
    return value


def _source_ref_dicts(pairs) -> list:
    """把 (来源类型, 标识) 收成可回查来源引用；类型不在词汇表或标识为空即不生成。"""
    refs = []
    seen = set()
    for source_type, source_id in pairs:
        ref = SourceRef.of(source_type, source_id)
        if ref is None:
            continue
        marker = (ref.source_type, ref.source_id)
        if marker in seen:
            continue
        seen.add(marker)
        refs.append(ref.to_dict())
    return refs


class ObjectEvidenceCollector:
    def __init__(self, *, account_id: int, ledger_id: Optional[int], as_of: Optional[date]):
        self.account_id = account_id
        self.ledger_id = ledger_id
        self.as_of = as_of
        self._rows = []

    @property
    def rows(self) -> tuple[dict, ...]:
        return tuple(self._rows)

    def record(
        self,
        *,
        section: str,
        category: str,
        source_document: Optional[dict],
        key_suffix: str = "",
        outcome: str,
        expected=None,
        actual=None,
        evidence_identity: str = "independent",
        source_refs: Optional[list] = None,
        reason: Optional[str] = None,
        scope: Optional[str] = None,
        balance_scope: Optional[str] = None,
    ) -> None:
        """记录一个对象的本次核对结果（身份 + 截止日与范围 + 结论与来源）。"""
        source_document = source_document or {}
        source_kind = source_document.get("kind")
        source_id = source_document.get("id")
        row = {
            "key": _object_key(section, category, source_kind, source_id, key_suffix),
            "account_id": self.account_id,
            "ledger_id": self.ledger_id,
            "section": section,
            "category": category,
            "source_kind": source_kind,
            "source_id": source_id,
            "key_suffix": key_suffix or "",
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "scope": scope,
            "outcome": outcome,
            "expected": _evidence_value(expected),
            "actual": _evidence_value(actual),
            "evidence_identity": evidence_identity,
            "source_refs": list(source_refs or []),
            "reason": reason,
        }
        if balance_scope is not None:
            row["balance_scope"] = balance_scope
        self._rows.append(row)


_AGGREGATE_SOURCE_CONFLICT_CATEGORIES = frozenset({
    "receipt_voucher", "payment_voucher", "receipt_bank_flow", "payment_bank_flow",
    "settlement_target", "settlement_voucher_partner",
    "sale_order_payment_status", "purchase_order_payment_status",
    "order_status_unverified", "order_voucher_amount", "order_voucher_partner", "return_voucher_amount", "return_voucher_partner",
    "opening_voucher_line", "opening_multiple_active", "receivable_by_customer", "payable_by_supplier",
    "cash_flow_voucher_missing", "cash_flow_voucher_mismatch", "cash_flow_unclassified",
    "bank_account_book_movement", "bank_fee_source",
})


def _aggregate_source_conflicts(items: list, sources: list) -> bool:
    """同一原单仍有独立不符时，汇总相等不得用于解除过去的差异。"""
    refs = {SourceRef.of(kind, entity_id) for kind, entity_id in sources}
    refs.discard(None)
    for item in items:
        source = item.get("source_document") or {}
        if (item.get("category") in _AGGREGATE_SOURCE_CONFLICT_CATEGORIES
                and item.get("status") in (ITEM_DIFFERENCE, ITEM_PENDING)
                and SourceRef.of(source.get("kind"), source.get("id")) in refs):
            return True
    return False


def finalize_object_evidence(rows: Sequence[dict], items: list) -> list:
    """各域逐原单、分户核对都完成后，才能给汇总相等的结果最终正证。

    汇总行先于部分分户检查生成；凭证金额/往来身份也在订单与期初域产生。
    不借两边错额相抵，或跨客商抵消，给历史相等结果解除依据。
    """
    # Finalization is a separate pure, cross-domain step, never an update to a domain result.
    result = [dict(row) for row in rows]
    for row in result:
        category = row.get("category")
        if category not in ("gl_receivable_balance", "gl_payable_balance", "gl_bank_balance") or row["outcome"] != EVIDENCE_MATCHED:
            continue
        sources = [(ref.get("source_type"), ref.get("source_id"))
                   for ref in row.get("source_refs") or []]
        party_category = {"gl_receivable_balance": "receivable_by_customer", "gl_payable_balance": "payable_by_supplier",
                          "gl_bank_balance": "bank_account_book_movement"}[category]
        if (_aggregate_source_conflicts(items, sources)
                or any(item.get("category") == party_category
                       and item.get("status") in (ITEM_DIFFERENCE, ITEM_PENDING) for item in items)):
            row["outcome"] = EVIDENCE_UNCOVERED
            row["reason"] = "同范围原单、凭证或分户仍不符；汇总相等不是独立核清依据"
    return result

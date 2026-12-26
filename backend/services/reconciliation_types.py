"""对账/月结相关数据形状（TypedDict）：替代裸 dict 约定，字段契约集中在此。"""
from typing import Any, Optional, TypedDict


class ReconciliationItem(TypedDict, total=False):
    key: str
    section: str
    category: str
    category_label: str
    root_cause: str
    root_cause_label: str
    status: str
    is_difference: bool
    ledger: dict
    earliest_date: Optional[str]
    source_document: dict
    related_transactions: list
    related_vouchers: list
    expected_value: Optional[str]
    actual_value: Optional[str]
    actual_display: Optional[str]
    missing_actual: bool
    difference_amount: Optional[str]
    difference_direction: Optional[str]
    difference_direction_label: Optional[str]
    basis: str
    handling_entry: dict
    notes: list
    evidence_identity: str


class ObjectEvidence(TypedDict, total=False):
    """单次核对针对一个对象的内部结果（#496）：身份、本次结论与来源。"""
    key: str
    account_id: int
    ledger_id: Optional[int]
    section: str
    category: str
    source_kind: Optional[str]
    source_id: Any
    key_suffix: str
    as_of: Optional[str]
    scope: str
    outcome: str
    expected: Any
    actual: Any
    evidence_identity: str
    source_refs: list[dict]
    reason: Optional[str]


class Blocker(TypedDict, total=False):
    code: str
    message: str
    source: str
    condition: str
    condition_label: str
    detail_kind: str
    enforced: bool
    item_keys: list
    items: list[Any]

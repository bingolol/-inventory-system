"""核销/冲红共同事实源：仅认明确原单、真实归属及日期，不计算或推断金额。

命令入口可以依据同一事实决定能否写入；独立核对按原始业务与过账两侧另行计算。
只使用既有 SourceRef 形状，不另建来源字典、第二账套映射或持久金额。
"""
from dataclasses import dataclass
from datetime import date, datetime

from source_ref import SourceRef

CONFIRMED = "confirmed"
UNKNOWN = "unknown"
CONFLICT = "conflict"

# 核销确认方案的依据标识由领域层统一；预演和独立核对共用同一口径。
BASIS_LINKED_SALE_ORDER = "linked_sale_order"
BASIS_SAME_CUSTOMER_SAME_AMOUNT = "same_customer_same_amount"
BASIS_SINGLE_CANDIDATE = "single_candidate"
BASIS_BUSINESS_DATE_FIFO = "business_date_fifo"


def strict_document_ref(kind, entity_id) -> SourceRef | None:
    """真实单据主键是正整数，不将文本、布尔或报表定位符当成实体 ID。"""
    if type(entity_id) is not int or entity_id <= 0:
        return None
    ref = SourceRef.of(kind, entity_id)
    return ref if ref is not None and ref.is_document else None


def _day(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else None


@dataclass(frozen=True)
class OwnedSource:
    ref: SourceRef
    account_id: int
    business_date: date | None


def owned_document(kind, entity_id, account_id, business_date=None) -> OwnedSource | None:
    ref = strict_document_ref(kind, entity_id)
    if ref is None or type(account_id) is not int or account_id <= 0:
        return None
    # 目标资产可能只有折旧日期：调用者没有真实交易日期时必须留空。
    return OwnedSource(ref, account_id, _day(business_date))


@dataclass(frozen=True)
class SettlementSourceFact:
    status: str
    reason: str
    source: OwnedSource | None
    declared_target: SourceRef | None
    observed_target: OwnedSource | None

    @property
    def confirmed(self) -> bool:
        return self.status == CONFIRMED


def assess_settlement_source(expected_account_id: int, source: OwnedSource | None,
                             declared_target: SourceRef | None,
                             observed_target: OwnedSource | None, *,
                             allow_unallocated: bool = False) -> SettlementSourceFact:
    """原业务归属于同一已验证账套、真实来源日期齐全、声明的目标与实查一致才确认。

    allow_unallocated 只允许调用方已经核实为合法未分配业务、明确无目标时使用；
    不由缺字段推断合法未分配，不使用金额、对方名称或下一个编号猜测匹配。
    """
    def fact(status, reason):
        return SettlementSourceFact(status, reason, source, declared_target, observed_target)

    if type(expected_account_id) is not int or expected_account_id <= 0 or source is None:
        return fact(UNKNOWN, "缺少可验证账套或来源")
    if source.account_id != expected_account_id:
        return fact(CONFLICT, "来源不属于已验证账套")
    if source.business_date is None:
        return fact(UNKNOWN, "真实来源业务日期缺失")
    if declared_target is None:
        if allow_unallocated and observed_target is None:
            return fact(CONFIRMED, "已明确的合法未分配原业务")
        return fact(UNKNOWN, "核销对象未明确或部分字段缺失")
    if observed_target is None:
        return fact(UNKNOWN, "同账套未查到声明的核销对象")
    if observed_target.account_id != expected_account_id:
        return fact(CONFLICT, "核销对象不属于已验证账套")
    if observed_target.ref != declared_target:
        return fact(CONFLICT, "实际核销对象类型或标识与声明不同")
    return fact(CONFIRMED, "同账套明确原单关系")


@dataclass(frozen=True)
class JournalSource:
    ledger_id: int
    move_id: int
    source: SourceRef | None
    business_date: date | None
    is_reversal: bool
    state: str
    reversed_entry_id: int | None = None


@dataclass(frozen=True)
class ReversalOriginFact:
    status: str
    reason: str
    original_source: SourceRef | None = None
    original_date: date | None = None


def assess_reversal_origin(expected_ledger_id: int, reversal: JournalSource,
                           original: JournalSource | None) -> ReversalOriginFact:
    """核对已过账反向凭证的明确原凭证指针，保留实际原业务来源与日期。"""
    if type(expected_ledger_id) is not int or expected_ledger_id <= 0:
        return ReversalOriginFact(UNKNOWN, "缺少可验证总账")
    if reversal.ledger_id != expected_ledger_id:
        return ReversalOriginFact(CONFLICT, "反向凭证不属于已验证总账")
    if (type(reversal.reversed_entry_id) is not int or reversal.reversed_entry_id <= 0
            or reversal.business_date is None or not reversal.is_reversal or reversal.state != "posted"):
        return ReversalOriginFact(UNKNOWN, "未核实有效原凭证指针")
    if original is None:
        return ReversalOriginFact(UNKNOWN, "同总账未查到原凭证")
    if (original.ledger_id != expected_ledger_id or original.move_id != reversal.reversed_entry_id
            or original.is_reversal or original.state != "posted"):
        return ReversalOriginFact(CONFLICT, "原凭证身份或有效状态不一致")
    if original.source is None or original.business_date is None:
        return ReversalOriginFact(UNKNOWN, "原凭证业务来源或实际日期缺失")
    return ReversalOriginFact(CONFIRMED, "明确指向同总账已过账原凭证",
                              original.source, original.business_date)

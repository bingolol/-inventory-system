"""Actual bank source checks shared by previews, command validation and impact proof.

These policies resolve explicit bank facts, never execute a command, post a
voucher, create a bank row, confirm an attempt or manage a transaction. Callers
choose the existing read/locked phase; only the dispatcher authorizes writes.
The current source relationship authority remains services.bank_source. The
historical voucher owner and strict repair evidence remain separate predicates.
"""
from typing import Any, Optional

from services.bank_account_source import require_bank_account
from enums import BANK_ENTRY_KIND_VALUES, BankEntryKind, TransactionType
from errors import BusinessError, ErrorCode, legal_values_text
from models import BankTransaction
from operation_result import EntityType
from schemas.bank import BankTransactionCreate
from services.bank_source import (
    get_bank_transaction, original_bank_move, reject_linked, require_bank_source_status,
)
from utils import _d


def _already_recorded_bank_txn(db: Any, account_id: int, data: Optional[BankTransactionCreate]):
    """同账本内同幂等请求号已落流水时返回该行，否则 None。

    幂等判定的唯一实现：Command 的重放钩子与 handler 都调这里，不各写一份查询。
    键为空=调用方没带请求号，不参与重试判定（兼容旧行为，照 Expense.request_id 口径）。
    """
    if data is None:
        return None
    request_id = (data.client_request_id_l1 or "").strip() or None
    if not request_id:
        return None
    return db.query(BankTransaction).filter(
        BankTransaction.account_id == account_id,
        BankTransaction.client_request_id_l1 == request_id,
    ).first()


def bank_slip_matches(transaction: BankTransaction, data: BankTransactionCreate, *,
                      day=None) -> bool:
    """同键重放只放行同一笔流水；键撞到不同内容按重复提交拒绝（照 Payment 口径）。

    日期按日历日比较（照 domain.cash_request_facts.business_date）；reference_no 引擎侧
    strip 后落库，比较前同样 strip。
    """
    data_date = day if day is not None else data.transaction_date
    tx_date = (transaction.transaction_date_l1.date()
               if transaction.transaction_date_l1 and hasattr(transaction.transaction_date_l1, "date")
               else transaction.transaction_date_l1)
    return (
        transaction.bank_account_id == data.bank_account_id
        and transaction.transaction_type == data.transaction_type
        and _d(transaction.amount_l1) == _d(data.amount)
        and tx_date == data_date
        and (transaction.description or "") == (data.description or "")
        and (transaction.reference_no or "") == (data.reference_no or "").strip()
    )


def resolve_bank_slip(db: Any, account_id: int, data: BankTransactionCreate):
    """只读查重。旧解析仅供核对已成功的同键请求，新记取本地日期。"""
    existing = _already_recorded_bank_txn(db, account_id, data)
    if existing is None:
        if not data.calendar_input:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"field": "transaction_date", "details": "请按回单填写日期 YYYY-MM-DD，不用纯数字。"},
                ai_instruction="STOP_RETRYING. 先核对原流水；别把纯数字当时间戳，别换号补录。",
            )
        return None
    legacy_wall = data.legacy_wall
    # 旧版本直接丢掉时区；跨日时只有历史落库时间也相同才按原请求回读。
    old_exact = (
        data.legacy_aware and legacy_wall is not None
        and existing.transaction_date_l1 == legacy_wall
        and bank_slip_matches(existing, data, day=legacy_wall.date())
    )
    # 紧凑文本若按旧解析，不同的 YYYYMMDD 可能仅差一秒，不能只比错误日期的年月日。
    date_match = data.calendar_input and bank_slip_matches(
        existing, data, day=data.transaction_date)
    if not old_exact and not date_match:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"银行流水幂等请求号已被另一笔流水使用（原流水 #{existing.id}）；"
                             "先核对原记录；改口不是新流水，不能换号重记",
                  "bank_transaction_id": existing.id,
                  "client_request_id_l1": (data.client_request_id_l1 or "").strip()},
            ai_instruction="STOP_RETRYING. 未改原记录；仅有确切另一笔流水时才另用新号。",
        )
    return existing


def require_bank_recognition_source(db, account_id, bank_transaction_id, entry_type, *, lock: bool):
    """预演与正式只认原流水；正式仍在自己的事务内加锁并重新核验。"""
    kind = entry_type
    if kind not in (BankEntryKind.INTEREST_INCOME, BankEntryKind.BANK_FEE):
        raise BusinessError(
            code=ErrorCode.BANK_ENTRY_KIND_INVALID,
            action_data={"options": list(BANK_ENTRY_KIND_VALUES)},
            data={"entry_type": kind,
                  "valid_values_text": legal_values_text(BANK_ENTRY_KIND_VALUES)},
        )

    tx = get_bank_transaction(db, account_id, bank_transaction_id, lock=lock)
    if not tx:
        raise BusinessError(
            code=ErrorCode.BANK_TRANSACTION_NOT_FOUND,
            data={"bank_transaction_id": bank_transaction_id},
        )
    authority = require_bank_source_status(db, tx, {"unclaimed", EntityType.BANK_ENTRY.value})

    # 方向一致性：利息收入只配流入、手续费只配流出（金额/方向从流水读取，不可倒选）
    is_interest = kind == BankEntryKind.INTEREST_INCOME
    actual_inflow = tx.transaction_type == TransactionType.INFLOW
    if is_interest != actual_inflow:
        raise BusinessError(
            code=ErrorCode.BANK_TRANSACTION_DIRECTION_MISMATCH,
            data={
                "bank_transaction_id": tx.id,
                "actual_direction_label": "流入" if actual_inflow else "流出",
                "kind_label": "利息收入" if is_interest else "手续费",
                "expected_direction_label": "流入" if is_interest else "流出",
            },
        )

    bank_account = require_bank_account(db, account_id, tx.bank_account_id)

    # 同键已有正向凭证（recognize 重复请求 / CreateBankEntry 已落凭证）→ 幂等返回
    existing_move = original_bank_move(db, tx)
    if ((authority["status"] == "bank_entry") != (existing_move is not None)
            or (existing_move is not None and authority["voucher_id"] != existing_move.id)):
        reject_linked(tx)

    return tx, bank_account, existing_move


def require_bank_entry_kind(entry_type):
    if entry_type not in BANK_ENTRY_KIND_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"无效 entry_type: {entry_type}，仅支持 interest_income / bank_fee"},
        )


def require_bank_entry_account(db, account_id, bank_account_id, *, lock):
    if bank_account_id is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "bank_account_id", "field_label": "实际银行账户"},
            ai_instruction="STOP_RETRYING. 先核对原回单，不自动选取首户或记作现金。",
        )
    return require_bank_account(db, account_id, bank_account_id, lock=lock)


def require_new_bank_entry_source(db, account_id, entry_type, bank_account_id, *, lock):
    require_bank_entry_kind(entry_type)
    return require_bank_entry_account(db, account_id, bank_account_id, lock=lock)


def require_bank_reverse_source(db, account_id, bank_transaction_id):
    tx = get_bank_transaction(db, account_id, bank_transaction_id, lock=True)
    if tx is None:
        raise BusinessError(code=ErrorCode.CASH_FLOW_NOT_FOUND,
                            data={"transaction_id": bank_transaction_id})
    authority = require_bank_source_status(db, tx, {"unclaimed", EntityType.BANK_ENTRY.value, "reversed"})
    if authority["status"] == "reversed" and (
        tx.source_type is not None or not tx.is_reversed or any(
            ref["entity_type"] != EntityType.BANK_ENTRY.value for ref in authority["source_refs"]
        )
    ):
        reject_linked(tx)
    return tx, authority

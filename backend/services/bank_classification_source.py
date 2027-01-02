"""现金流分类的同账流水与认领事实核验，不执行命令。"""
from typing import Any
from errors import BusinessError, ErrorCode, legal_values_text
from models import BankTransaction, BankTransactionClassification
from operation_result import EntityType
from services.bank_source import require_bank_source_status



def _classify_item_code(cmd) -> str:
    """认领项目码归一化：去空格转大写。归一化只在这里做，校验与写入共用。"""
    return (cmd.data.cash_flow_item_code or "").strip().upper() if cmd.data else ""


def _require_legal_cash_flow_item(cmd, db) -> None:
    """项目码必须在现金流量表法定清单内：报表行不是自由文本。"""
    from crud.finance.cash_flow_classifier import CF_LINE_MAP

    valid_codes = tuple(CF_LINE_MAP)
    if _classify_item_code(cmd) not in valid_codes:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"现金流量表项目码不合法，只能是：{legal_values_text(valid_codes)}"},
        )


def _load_transaction_for_classification(db: Any, account_id: int, tx_id: int):
    """取待认领的流水行并加锁；派发器的校验步骤与 handler 共用这一份查询。"""
    return db.query(BankTransaction).filter(
        BankTransaction.id == tx_id,
        BankTransaction.account_id == account_id,
    ).with_for_update().first()


def _require_classifiable_transaction(cmd, db) -> None:
    """流水必须存在且未冲红：已冲红的流水不再接受分类认领。"""
    tx = _load_transaction_for_classification(
        db, cmd.account_id, cmd.bank_transaction_id)
    if not tx:
        raise BusinessError(
            code=ErrorCode.BANK_TRANSACTION_NOT_FOUND,
            data={"bank_transaction_id": cmd.bank_transaction_id},
        )
    require_bank_source_status(db, tx, {"unclaimed", EntityType.BANK_ENTRY.value, "linked_document", "unallocated_repayment"})


def _load_active_classification(db: Any, account_id: int, tx_id: int):
    """取该流水当前生效的认领行并加锁；派发器校验步骤与 handler 共用这一份查询。"""
    return db.query(BankTransactionClassification).filter(
        BankTransactionClassification.bank_transaction_id == tx_id,
        BankTransactionClassification.account_id == account_id,
        BankTransactionClassification.is_active == True,  # noqa: E712  SQL 布尔列
    ).with_for_update().first()


def _require_active_classification(cmd, db) -> None:
    """没有生效认领就无需撤销：明确拒绝，不静默成功。"""
    if _load_active_classification(db, cmd.account_id, cmd.bank_transaction_id) is None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "该流水当前没有生效的分类认领，无需撤销"},
        )
    _require_classifiable_transaction(cmd, db)

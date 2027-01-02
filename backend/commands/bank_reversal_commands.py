"""银行流水原件冲销命令；实际原件和资金效果由统一规则核验。"""

from utils.dataclass_compat import dataclass
from typing import Any

import models

from .base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_bank import BANK_REVERSE_IMPACT
from errors import BusinessError, ErrorCode
from services.bank_action_source import require_bank_reverse_source


def _reverse_bank_transaction_date(cmd, db):
    from services.bank_source import get_bank_transaction, original_bank_move

    tx = get_bank_transaction(db, cmd.account_id, cmd.bank_transaction_id)
    if tx is None or tx.is_reversed:
        return None  # already completed reversal can be read again
    move = original_bank_move(db, tx)
    return tx.transaction_date_l1, move.date_l1 if move is not None else None


def _validate_bank_reverse(cmd, db):
    return require_bank_reverse_source(db, cmd.account_id, cmd.bank_transaction_id)


def _audit_bank_reverse(cmd, db, result):
    if result.get("is_reversed") is True:
        return ()  # exact existing mirror replay writes no new operation
    tx = db.query(models.BankTransaction).filter_by(
        account_id=cmd.account_id, id=cmd.bank_transaction_id).one()
    return (AuditRecord("reverse", "bank_transaction", tx.id,
                        f"冲红银行流水: {tx.transaction_type} {tx.amount_l1}"),)


@dataclass
class ReverseBankTransaction(Command):
    business_date_field = _reverse_bank_transaction_date
    period_closed_action = "红冲银行流水"
    """银行流水冲红命令

    包装 reversal_ops.reverse_bank_transaction 为统一 Command 入口。
    手录流水无凭证 → 镜像流水冲红（现金流净额归零）；利息/手续费有 BANK_ENTRY
    凭证 → 凭证+流水双冲（reverse_journal 无凭证时返回 None，不报错）。
    同时反向 BankTransaction 流水，原记录保留留审计。
    """
    bank_transaction_id: int = 0
    contract = CommandContract(
        validation=(ValidationCheck("canonical_bank_reverse_source", _validate_bank_reverse),),
        audit=_audit_bank_reverse, impact=BANK_REVERSE_IMPACT,
    )


@register(ReverseBankTransaction)
class ReverseBankTransactionHandler(CommandHandler):
    def handle(self, cmd: ReverseBankTransaction, db: Any) -> Any:
        from commands.reversal_ops import reverse_bank_transaction

        _, authority = _validate_bank_reverse(cmd, db)
        if authority["status"] == "reversed":
            # 幂等：重复冲红不报错、不再生成第二条镜像流水
            return {
                "message": "银行流水已冲红，未重复生成冲销流水",
                "bank_transaction_id": cmd.bank_transaction_id,
                "is_reversed": True,
            }

        result = reverse_bank_transaction(db, cmd.account_id, cmd.bank_transaction_id)
        if not result:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                data={"details": "未取得实际资金冲红镜像，本次不确认成功"})

        return {
            "message": "银行流水冲红成功",
            "bank_transaction_id": cmd.bank_transaction_id,
        }

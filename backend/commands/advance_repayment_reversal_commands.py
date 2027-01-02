"""Undo an actual repayment: mirror direct funds, or only reverse the unallocated bank recognition."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
import models
from commands.base import Command, CommandHandler, register
from commands.contract import CommandContract, ValidationCheck
from commands.impact_repayment_lifecycle import (REVERSE_REPAYMENT_IMPACT,
    reversal_source)
from errors import BusinessError, ErrorCode
from finance_integration import reverse_journal, require_reversal_move
from lineage import writes
from operation_result import EntityType, OperationResult, OperationType
from services.bank_source import get_bank_transaction
from utils import _d
from models import (
    PersonalAdvance,
    PersonalAdvanceRepayment,
)
from services.repayment_allocations import (rollback_repayment_allocations, sync_allocation_status, derive_advances)
from commands.repayment_audit import repayment_lifecycle_audit

def _repayment_reverse_date(cmd, db):
    repayment = db.query(PersonalAdvanceRepayment).filter_by(
        account_id=cmd.account_id, id=cmd.repayment_id).first()
    if repayment is None:
        return None
    tx = get_bank_transaction(db, cmd.account_id, repayment.bank_transaction_id)
    from services.voucher_derivation import find_reversible_original_move
    from services.accounting_periods import get_ledger

    ledger = get_ledger(db, cmd.account_id)
    move = find_reversible_original_move(
        db, ledger.id, EntityType.PERSONAL_ADVANCE_REPAY.value, repayment.id
    ) if ledger is not None else None
    return (repayment.repayment_date_l1, tx.transaction_date_l1 if tx is not None else None,
            move.date_l1 if move is not None else None)



@dataclass
class ReversePersonalAdvanceRepayment(Command):
    business_date_field = _repayment_reverse_date
    period_closed_action = "红冲个人垫付偿还"
    advance_id: int = 0
    repayment_id: int = 0
    contract = CommandContract(validation=(ValidationCheck("actual_original_repayment",reversal_source),),
        audit=lambda cmd,db,result:repayment_lifecycle_audit(db,cmd.account_id,result,operation="reverse"),impact=REVERSE_REPAYMENT_IMPACT)



@register(ReversePersonalAdvanceRepayment)
class ReversePersonalAdvanceRepaymentHandler(CommandHandler):
    @writes(PersonalAdvance.paid_amount_l4)
    def handle(self, cmd: ReversePersonalAdvanceRepayment, db: Any) -> Any:
        from schemas import PersonalAdvanceOut

        account_id = cmd.account_id
        advance_id = cmd.advance_id
        repayment_id = cmd.repayment_id

        repayment = db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.id == repayment_id,
            models.PersonalAdvanceRepayment.account_id == account_id,
        ).with_for_update().first()
        if not repayment:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "个人垫付偿还记录", "order_id": repayment_id},
            )
        if repayment.is_reversed:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"偿还记录 #{repayment_id} 已冲红，不可重复操作"},
                ai_instruction="STOP_RETRYING. 该偿还记录已冲红。",
            )
        # 归属校验收口到分配明细（#305）：该偿还必须当前归属这张垫付单
        # （活跃分配行），或本身是直接偿还形态（advance_id 直挂的存量兼容）
        attributed = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
            models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
            models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
            models.PersonalAdvanceRepaymentAllocation.advance_id == advance_id,
            models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
        ).first() is not None
        if not attributed and repayment.advance_id != advance_id:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "个人垫付偿还记录", "order_id": repayment_id,
                      "details": f"偿还记录 #{repayment_id} 未分配到垫付单 #{advance_id}"},
            )

        advance = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_id,
            models.PersonalAdvance.account_id == account_id,
        ).with_for_update().first()
        if not advance:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "个人垫付单", "order_id": advance_id},
            )

        reversal_source(cmd,db)
        repay_amount = _d(repayment.amount_l1)

        if repayment.bank_transaction_id is not None:
            from commands.reversal_ops import reverse_bank_transaction
            if reverse_bank_transaction(db, account_id, repayment.bank_transaction_id) is None:
                raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"直接偿还实际资金镜像生成失败"})

        require_reversal_move(reverse_journal(db, account_id, EntityType.PERSONAL_ADVANCE_REPAY.value, repayment_id), "原偿还凭证", repayment_id)

        repayment.is_reversed = True
        repayment.reversed_at = datetime.now()
        db.flush()

        # 偿还整笔作废 → 其全部分配明细回滚，受影响垫付单的台账按明细重算（#305）
        rolled = rollback_repayment_allocations(db, repayment)
        derive_advances(db, account_id, [advance_id] + [row.advance_id for row in rolled])
        sync_allocation_status(db, repayment)

        db.refresh(advance)
        db.refresh(repayment)
        advance_out = PersonalAdvanceOut.model_validate(advance).model_dump()

        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,
            entity_id=repayment_id,
            summary=f"偿还记录 #{repayment_id} 已红冲",
            ai_hint=(
                f"已冲回其他应付款 {repay_amount}，垫付单 {advance.advance_no} 状态: "
                f"{advance.repayment_status}，未还余额 {advance_out['remaining_amount']}。"
            ),
            data={"repayment_id": repayment_id, "is_reversed": True, "advance": advance_out},
            changes={
                "other_payable": {"amount": f"+{repay_amount}"},
                "advance_id": advance_id,
                "repayment_status": advance.repayment_status,
                "remaining_amount": advance_out["remaining_amount"],
            },success=True).to_dict()



@dataclass
class ReverseUnallocatedRepayment(Command):
    business_date_field = _repayment_reverse_date
    period_closed_action = "红冲待分配偿还凭证"
    """红冲待分配偿还凭证：只冲凭证，不镜像银行流水。

    银行钱确实出去了，撤销的只是「这笔支出是偿还垫付」这个账务认定；流水原样保留，
    总账与流水模块的差额重新显式存在。指定了垫付单的偿还走 ReversePersonalAdvanceRepayment。
    """
    repayment_id: int = 0
    contract = CommandContract(validation=(ValidationCheck("actual_original_repayment",reversal_source),),
        audit=lambda cmd,db,result:repayment_lifecycle_audit(db,cmd.account_id,result,operation="reverse"),impact=REVERSE_REPAYMENT_IMPACT)



@register(ReverseUnallocatedRepayment)
class ReverseUnallocatedRepaymentHandler(CommandHandler):
    def handle(self, cmd: ReverseUnallocatedRepayment, db: Any) -> Any:
        account_id = cmd.account_id
        repayment_id = cmd.repayment_id

        repayment = db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.id == repayment_id,
            models.PersonalAdvanceRepayment.account_id == account_id,
            models.PersonalAdvanceRepayment.advance_id.is_(None),
        ).with_for_update().first()
        if not repayment:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "待分配偿还记录", "order_id": repayment_id},
            )
        if repayment.is_reversed:
            raise BusinessError(
                code=ErrorCode.REPAYMENT_ALREADY_REVERSED,
                data={"repayment_id": repayment_id},
            )

        reversal_source(cmd,db)
        repay_amount = _d(repayment.amount_l1)
        require_reversal_move(reverse_journal(db, account_id, EntityType.PERSONAL_ADVANCE_REPAY.value, repayment_id), "原偿还凭证", repayment_id)

        repayment.is_reversed = True
        repayment.reversed_at = datetime.now()
        db.flush()

        # 偿还作废 → 已落地的分配明细一并回滚，受影响垫付单的台账按明细重算（#305）
        rolled = rollback_repayment_allocations(db, repayment)
        derive_advances(db, account_id, [row.advance_id for row in rolled])
        sync_allocation_status(db, repayment)

        db.refresh(repayment)
        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,
            entity_id=repayment_id,
            summary=f"待分配偿还凭证 #{repayment_id} 已红冲",
            ai_hint=(
                f"其他应付款已冲回 {repay_amount}。银行流水原样保留、未新建镜像支出："
                "钱确实付出去了，撤销的只是偿还认定，总账与流水模块的差额重新显式存在。"
            ),
            data={"repayment_id": repayment_id, "is_reversed": True},
            changes={"other_payable": {"amount": f"+{repay_amount}"}},
            success=True,
        ).to_dict()

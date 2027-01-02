"""Reverse an advance from its own original voucher or close a linked advance only within its verified parent."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_linked_advance_close import LINKED_ADVANCE_CLOSE_IMPACT, actual_close
from commands.impact_advance_reverse import ADVANCE_REVERSE_IMPACT
from errors import BusinessError, ErrorCode
from finance_integration import reverse_journal
from operation_result import EntityType, OperationResult, OperationType
from services.payable_status import recalculate_payment_status
from models import (
    PersonalAdvance,
)
from services.advance_reversal_source import validate_advance_reversal

def validate_advance_reverse(cmd, db):
    return validate_advance_reversal(db, cmd.account_id, cmd.advance_id)


def _linked_advance_close_day(cmd, db):
    row = db.query(PersonalAdvance).filter_by(account_id=cmd.account_id,id=cmd.advance_id).first()
    return (cmd.effective_date or row.advance_date_l1) if row else None



@dataclass
class CloseLinkedAdvance(Command):
    """Internal child, never registered as an HTTP/MCP user write action."""
    business_date_field = _linked_advance_close_day
    advance_id: int = 0
    source_kind: str = ""
    source_id: int = 0
    effective_date: Optional[date] = None
    contract = CommandContract(
        impact=LINKED_ADVANCE_CLOSE_IMPACT,
        validation=(ValidationCheck("actual_parent_impact_required", lambda cmd, db: _require_close_frame(cmd, db)),),
        audit=lambda cmd, db, result: (AuditRecord(operation="reverse",entity_type=EntityType.PERSONAL_ADVANCE.value,
            entity_id=result["advance_id"],detail=f"原业务 {cmd.source_kind} #{cmd.source_id} 同步关闭关联垫付",
            business_source={"model":cmd.source_kind,"id":cmd.source_id,"voucher_id":result["voucher_id"]}),),
    )



def _require_close_frame(cmd, db):
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    frame = db.info.get(IMPACT_FRAME_KEY)
    if frame is None or frame.parent is None or frame.plan.command_name != "CloseLinkedAdvance":
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"必须由真实原业务反向命令调用关联垫付关账"})



@register(CloseLinkedAdvance)
class CloseLinkedAdvanceHandler(CommandHandler):
    def handle(self, cmd: CloseLinkedAdvance, db: Any) -> Any:
        return actual_close(cmd, db)



def _standalone_advance_reverse_day(cmd, db):
    row = db.query(PersonalAdvance).filter_by(account_id=cmd.account_id, id=cmd.advance_id).first()
    # Standalone reversal is tied to the original advance date. Only the
    # internal CloseLinkedAdvance child accepts an explicit effective date.
    return row.advance_date_l1 if row else None



@dataclass
class ReversePersonalAdvance(Command):
    business_date_field = _standalone_advance_reverse_day
    advance_id: int = 0
    contract = CommandContract(
        impact=ADVANCE_REVERSE_IMPACT,
        validation=(ValidationCheck("actual_original_advance", lambda cmd, db: validate_advance_reversal(db,cmd.account_id,cmd.advance_id)),),
        audit=lambda cmd, db, result: (AuditRecord(operation="reverse",entity_type=EntityType.PERSONAL_ADVANCE.value,
            entity_id=cmd.advance_id,detail=result["summary"]),),
    )



@register(ReversePersonalAdvance)
class ReversePersonalAdvanceHandler(CommandHandler):
    def handle(self, cmd: ReversePersonalAdvance, db: Any) -> Any:
        from schemas import PersonalAdvanceOut

        account_id,advance_id=cmd.account_id,cmd.advance_id
        advance=validate_advance_reversal(db,account_id,advance_id)
        from services.personal_advance_link import posted_original_move
        original=posted_original_move(db,account_id,EntityType.PERSONAL_ADVANCE.value,advance_id)
        if original is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原垫付无唯一实际有效凭证，本次不得关闭"})
        actual_reversal=reverse_journal(db,account_id,EntityType.PERSONAL_ADVANCE.value,advance_id)
        if actual_reversal is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原垫付凭证未实际冲回，本次不得关闭"})

        advance.is_reversed = True
        advance.reversed_at = datetime.now()
        # SecureSession has autoflush=False. Record the actual close even without
        # a related payable; refresh must not discard the unflushed reversal.
        db.flush()
        if advance.settled_entity_type in (EntityType.EXPENSE.value, EntityType.PURCHASE_ORDER.value) and advance.settled_entity_id:
            recalculate_payment_status(
                db, account_id, advance.settled_entity_type, advance.settled_entity_id)


        db.refresh(advance)
        out = PersonalAdvanceOut.model_validate(advance).model_dump()

        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.PERSONAL_ADVANCE,
            entity_id=advance_id,
            summary=f"个人垫付单 {advance.advance_no} 已红冲",
            ai_hint="垫付凭证已冲红，原记录保留（审计可追溯）。",
            data=out,
            changes={
                "other_payable": {"amount": f"-{advance.amount}"},
                "is_reversed": True,
                "reversal_voucher_id": actual_reversal.id,
            },success=True).to_dict()

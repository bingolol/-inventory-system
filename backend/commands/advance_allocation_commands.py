"""Allocate or undo repayment attribution without new funding or vouchers; preview uses the same real command plan."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional
import models
from commands.base import Command, CommandHandler, register
from commands.contract import CommandContract, ValidationCheck
from commands.impact_repayment_lifecycle import (ALLOCATION_IMPACT, allocation_source, allocation_days, require_unique_allocation_targets)
from errors import BusinessError, ErrorCode
from lineage import writes
from operation_result import EntityType, OperationResult, OperationType
from schemas import (
    RepaymentAllocationCreate,
)
from services.repayment_facts import (
    active_allocated_for_advance, repayment_unallocated_total, repayment_recipient_warnings,
)
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from models import (
    PersonalAdvance,
)
from services.repayment_allocations import (create_allocation_row, sync_allocation_status, derive_advances)
from commands.repayment_audit import repayment_lifecycle_audit

def _checked_allocation_rows(cmd, db, *, lock=False):
    """Shared balance/duplicate checks; caller's original-source gate still applies.

    Preview only reads. Formal dispatch holds the write transaction and the
    handler retains its original repayment/advance locks and checks before DML.
    """
    account_id = cmd.account_id
    repayment_id = cmd.repayment_id

    repayment_query = db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.id == repayment_id,
        models.PersonalAdvanceRepayment.account_id == account_id,
    )
    repayment = (repayment_query.with_for_update() if lock else repayment_query).first()
    if not repayment:
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            data={"order_type": "偿还记录", "order_id": repayment_id},
        )
    if repayment.is_reversed:
        raise BusinessError(
            code=ErrorCode.REPAYMENT_ALREADY_REVERSED,
            data={"repayment_id": repayment_id},
        )

    unallocated = repayment_unallocated_total(db, repayment)
    if unallocated <= 0:
        raise BusinessError(
            code=ErrorCode.ALLOCATION_EXCEEDS_REPAYMENT,
            data={"repayment_id": repayment_id,
                  "amount": _d(repayment.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP),
                  "already_allocated": _d(repayment.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP),
                  "unallocated": Decimal("0"), "allocated_total": Decimal("0")},
            ai_instruction=(
                f"STOP_RETRYING. 偿还 #{repayment_id} 已无可分配余额，"
                "该笔金额已全额分配到垫付单；请改用其他偿还记录。"
            ),
        )

    items = cmd.data.allocations
    require_unique_allocation_targets(db,account_id,repayment_id,items)

    requested_total = sum((_d(item.amount) for item in items), Decimal("0"))
    requested_total = requested_total.quantize(Q2, rounding=ROUND_HALF_UP)
    already_allocated = _d(repayment.amount_l1) - unallocated
    if requested_total > unallocated:
        raise BusinessError(
            code=ErrorCode.ALLOCATION_EXCEEDS_REPAYMENT,
            data={"repayment_id": repayment_id,
                  "amount": _d(repayment.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP),
                  "already_allocated": already_allocated.quantize(Q2, rounding=ROUND_HALF_UP),
                  "unallocated": unallocated,
                  "allocated_total": requested_total},
            ai_instruction=(
                f"STOP_RETRYING. 偿还 #{repayment_id} 剩余可分配 {unallocated}，"
                f"本次请求分配 {requested_total}；请调低各行金额或减少分配行。"
            ),
        )

    checked = []
    for item in items:
        advance_query = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == item.advance_id,
            models.PersonalAdvance.account_id == account_id,
        )
        advance = (advance_query.with_for_update() if lock else advance_query).first()
        if not advance:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "个人垫付单", "order_id": item.advance_id},
            )
        if advance.is_reversed:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"垫付单 #{item.advance_id}（{advance.advance_no}）已冲红，不可接受分配"},
                ai_instruction=f"STOP_RETRYING. 垫付单 #{item.advance_id} 已冲红，请改选未冲红的垫付单。",
            )
        duplicate = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
            models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
            models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
            models.PersonalAdvanceRepaymentAllocation.advance_id == item.advance_id,
            models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
        ).first()
        if duplicate:
            raise BusinessError(
                code=ErrorCode.ALLOCATION_DUPLICATE,
                data={"reason_code": "active_existing", "repayment_id": repayment_id,
                      "advance_id": item.advance_id, "advance_no": advance.advance_no,
                      "allocation_id": duplicate.id},
            )
        allocated_amount = active_allocated_for_advance(db, account_id, item.advance_id)
        remaining = _d(advance.amount) - allocated_amount
        item_amount = _d(item.amount).quantize(Q2, rounding=ROUND_HALF_UP)
        if item_amount > remaining:
            raise BusinessError(
                code=ErrorCode.ALLOCATION_EXCEEDS_ADVANCE_BALANCE,
                data={"advance_id": item.advance_id, "advance_no": advance.advance_no,
                      "amount": item_amount,
                      "remaining": remaining.quantize(Q2, rounding=ROUND_HALF_UP),
                      "advance_amount": _d(advance.amount).quantize(Q2, rounding=ROUND_HALF_UP),
                      "paid_amount": allocated_amount},
                ai_instruction=(
                    f"STOP_RETRYING. 垫付单 {advance.advance_no} 未还余额 {remaining}，"
                    f"本次请求分配 {item_amount}；请调低该行金额或改分到其他垫付单。"
                ),
            )
        checked.append((advance, item_amount, remaining))

    return repayment, checked, requested_total, unallocated



@dataclass
class AllocateRepayment(Command):
    business_date_field = allocation_days  # 既有偿还及被分配垫付的真实原日期均须开放
    """把一笔偿还的金额拆分分配到多张垫付单，每行可部分金额。

    分配是纯归属动作：不产生凭证、不动 2241 总账、不新建银行流水；
    只写分配明细并把受影响垫付单的 paid_amount_l4 / repayment_status
    按明细重算，偿还记录的待分配额随之递减。
    """
    repayment_id: int = 0
    contract = CommandContract(
        validation=(ValidationCheck("actual_original_repayment", allocation_source),
                    ValidationCheck("actual_allocation_limits", _checked_allocation_rows)),
        audit=lambda cmd,db,result:repayment_lifecycle_audit(db,cmd.account_id,result,operation="create"),impact=ALLOCATION_IMPACT)

    data: Optional[RepaymentAllocationCreate] = None



def preview_allocate_repayment(cmd: AllocateRepayment, db: Any, *, write_intent) -> dict:
    """Resolve the real command plan and declared validations in a read snapshot.

    This is not a dispatch trial: no write frame, handler, audit or approval is
    created. The formal command independently repeats all checks under its lock.
    """
    from commands.base import _assert_period_open, _run_validation
    from commands.contract import assert_declared
    from commands.impact_contract import ImpactViolation
    from commands.impact_runtime import actual_auth_scope, verify_gl_ownership, _impact_error
    from commands.impact_repayment_lifecycle import _original
    from commands.impact_journal import journal_day
    from ledger_authority import current_ledger_authority, ledger_authority_scope

    scope = actual_auth_scope(db, cmd.account_id, write=False)
    if not current_ledger_authority().read_only:
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                            data={"message": "偿还分配预演必须使用只读账套授权"})
    # The write-intent proof is used only for the existing read-only
    # authorization/ownership gate. Keep read-only authority throughout all
    # business reads, so even an accidental raw SQL DML cannot post.
    with ledger_authority_scope(write_intent):
        verify_gl_ownership(db, scope, scope.gl_ledger_id, preconfirmation=True)
    contract = assert_declared(type(cmd))
    plan = contract.impact.resolve(cmd, db, scope)
    if plan.scope != scope or plan.command_name != type(cmd).__name__:
        raise _impact_error((ImpactViolation("INVALID_IMPACT_PLAN"),), cmd.account_id)
    _assert_period_open(cmd, db)
    _run_validation(cmd, db, contract)
    repayment, checked, total, unallocated = _checked_allocation_rows(cmd, db)
    _, bank_transaction, voucher = _original(db, scope.account_id, repayment)
    return {
        "preview_scope": "validated_plan",
        "account_id": scope.account_id,
        "gl_ledger_id": scope.gl_ledger_id,
        "repayment_id": repayment.id,
        "bank_transaction_id": bank_transaction.id,
        "voucher_id": voucher.id,
        "warnings": repayment_recipient_warnings(repayment.advance_id, repayment.is_reversed),
        "repayment_date": journal_day(repayment.repayment_date_l1).isoformat(),
        "unallocated_before": str(unallocated),
        "requested_total": str(total),
        "unallocated_after": str(unallocated - total),
        "allocations_count": len(checked),
        "allocations": [
            {"advance_id": advance.id, "advance_no": advance.advance_no,
             "advance_date": journal_day(advance.advance_date_l1).isoformat(),
             "amount": str(amount), "remaining_before": str(remaining),
             "remaining_after": str(remaining - amount)}
            for advance, amount, remaining in checked
        ],
    }



@register(AllocateRepayment)
class AllocateRepaymentHandler(CommandHandler):
    @writes(PersonalAdvance.paid_amount_l4)
    def handle(self, cmd: AllocateRepayment, db: Any) -> Any:
        from schemas import RepaymentAllocationOut

        account_id = cmd.account_id
        repayment_id = cmd.repayment_id
        repayment, checked, requested_total, _ = _checked_allocation_rows(cmd, db, lock=True)
        rows = [create_allocation_row(db, account_id, repayment, advance, amount)
                for advance, amount, _ in checked]
        affected_ids = [advance.id for advance, _, _ in checked]

        advances = derive_advances(db, account_id, affected_ids)
        sync_allocation_status(db, repayment)

        db.refresh(repayment)
        unallocated_after = repayment_unallocated_total(db, repayment)
        warnings = repayment_recipient_warnings(repayment.advance_id, repayment.is_reversed)
        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,
            entity_id=repayment_id,
            summary=(f"偿还 #{repayment_id} 已分配 {requested_total} 到 {len(rows)} 张垫付单，"
                     f"剩余待分配 {unallocated_after}"),
            ai_hint=(
                "分配只改明细归属：未产生凭证、未动 2241 总账、未新建银行流水；"
                "各垫付单已还金额与状态按分配明细重算。"
                + ("该笔偿还已全额分配。" if unallocated_after <= 0
                   else f"该笔偿还尚余待分配 {unallocated_after}。")
            ),
            data={
                "repayment_id": repayment_id,
                "unallocated_amount": unallocated_after,
                "warnings": warnings,
                "allocations": [RepaymentAllocationOut.model_validate(row).model_copy(
                    update={"warnings": warnings}).model_dump() for row in rows],
                "advances": [
                    {"id": advance.id, "advance_no": advance.advance_no,
                     "paid_amount": _d(advance.paid_amount_l4).quantize(Q2, rounding=ROUND_HALF_UP),
                     "repayment_status": advance.repayment_status}
                    for advance in advances
                ],
            },
            changes={
                "allocation": {"repayment_id": repayment_id, "rows": len(rows),
                               "total": f"{requested_total}"},
                "note": "分配不改总账，2241 余额不变",
            }, success=True).to_dict()



@dataclass
class ReverseRepaymentAllocation(Command):
    business_date_field = allocation_days  # 既有偿还及被分配垫付的真实原日期均须开放
    """撤销一条分配明细：翻 is_reversed 保留审计轨迹，不物理删行。

    分配从未产生凭证，撤销也不动总账；受影响垫付单的台账按明细重算，
    偿还记录的待分配额随之回升（回 pending）。
    """
    repayment_id: int = 0
    contract = CommandContract(validation=(ValidationCheck("actual_original_repayment",allocation_source),),
        audit=lambda cmd,db,result:repayment_lifecycle_audit(db,cmd.account_id,result,operation="reverse"),impact=ALLOCATION_IMPACT)

    allocation_id: int = 0



@register(ReverseRepaymentAllocation)
class ReverseRepaymentAllocationHandler(CommandHandler):
    @writes(PersonalAdvance.paid_amount_l4)
    def handle(self, cmd: ReverseRepaymentAllocation, db: Any) -> Any:
        from schemas import RepaymentAllocationOut

        account_id = cmd.account_id
        repayment_id = cmd.repayment_id
        allocation_id = cmd.allocation_id

        repayment = db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.id == repayment_id,
            models.PersonalAdvanceRepayment.account_id == account_id,
        ).with_for_update().first()
        if not repayment:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "偿还记录", "order_id": repayment_id},
            )

        allocation = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
            models.PersonalAdvanceRepaymentAllocation.id == allocation_id,
            models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
            models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
        ).with_for_update().first()
        if not allocation:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "偿还分配明细", "order_id": allocation_id},
            )
        if allocation.is_reversed:
            raise BusinessError(
                code=ErrorCode.ALLOCATION_ALREADY_REVERSED,
                data={"allocation_id": allocation_id},
            )

        allocation.is_reversed = True
        allocation.reversed_at = datetime.now()
        db.flush()  # 回滚翻位先落库，派生求和必须读到回滚后的活跃行集合

        advances = derive_advances(db, account_id, [allocation.advance_id])
        sync_allocation_status(db, repayment)

        db.refresh(allocation)
        db.refresh(repayment)
        unallocated_after = repayment_unallocated_total(db, repayment)
        advance = advances[0] if advances else None
        warnings = repayment_recipient_warnings(repayment.advance_id, repayment.is_reversed)
        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,
            entity_id=repayment_id,
            summary=(f"分配明细 #{allocation_id} 已撤销，偿还 #{repayment_id} 回升待分配 "
                     f"{unallocated_after}"),
            ai_hint=(
                "撤销只回滚明细归属：未产生反向凭证、未动 2241 总账；"
                "原行保留（is_reversed 标记）供审计追溯。"
            ),
            data={
                "repayment_id": repayment_id,
                "allocation": RepaymentAllocationOut.model_validate(allocation).model_copy(
                    update={"warnings": warnings}).model_dump(),
                "unallocated_amount": unallocated_after,
                "advance": ({"id": advance.id, "advance_no": advance.advance_no,
                             "paid_amount": _d(advance.paid_amount_l4).quantize(Q2, rounding=ROUND_HALF_UP),
                             "repayment_status": advance.repayment_status}
                            if advance else None),
            },
            changes={
                "allocation": {"allocation_id": allocation_id, "is_reversed": True},
                "note": "分配回滚不改总账，2241 余额不变",
            }, success=True).to_dict()

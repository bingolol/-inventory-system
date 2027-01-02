"""Recognize original repayments: either a fresh verified outflow or an existing bank source, never an allocation-only edit."""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any, Optional
import models
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_repayment import UNALLOCATED_REPAYMENT_IMPACT
from commands.impact_repayment_lifecycle import (DIRECT_REPAYMENT_IMPACT, direct_source)
from engine_bank import BankEngine
from enums import FlowBusinessKind, PersonalAdvanceStatus, RepaymentAllocationStatus, TransactionType
from errors import BusinessError, ErrorCode
from finance_integration import post_journal
from lineage import writes
from operation_result import EntityType, OperationResult, OperationType
from schemas import (
    PersonalAdvanceRepaymentCreate,
    UnallocatedRepaymentCreate,
)
from services.bank_source import active_repayment, get_bank_transaction
from services.repayment_facts import (
    require_repayment_bank, resolve_unallocated_bank_source,
    validate_direct_repayment_amount,
)
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from models import (
    PersonalAdvance,
    PersonalAdvanceRepayment,
)
from services.repayment_allocations import (create_allocation_row, derive_advance_ledger, sync_allocation_status)
from commands.repayment_audit import repayment_lifecycle_audit

def _repayment_bank_key(data: Optional[PersonalAdvanceRepaymentCreate]) -> Optional[str]:
    # 只用明确请求号，不用同日同额等内容猜测另一笔；复用银行流水既有唯一索引。
    value = (data.request_id or "").strip() if data else ""
    return ("advance-repayment:" + sha256(value.encode("utf-8")).hexdigest()) if value else None



def _repayment_result(repayment, advance, *, replayed=False):
    from schemas import PersonalAdvanceOut, PersonalAdvanceRepaymentOut

    original = PersonalAdvanceRepaymentOut.model_validate(repayment).model_dump()
    current = PersonalAdvanceOut.model_validate(advance).model_dump()
    amt = repayment.amount_l1
    changes = {"advance_id": advance.id, "repayment_status": advance.repayment_status,
               "remaining_amount": current["remaining_amount"]}
    if replayed:
        changes["replayed"] = True
        summary = f"原偿还记录 #{repayment.id} 已登记，本次未再次记账。"
        hint = "只读回原偿还及垫付单当前余额，不是又偿还一次。"
    else:
        changes["other_payable"] = {"amount": f"-{amt}"}
        summary = f"偿还个人垫付 {advance.advance_no} 成功，金额 {amt}，状态: {advance.repayment_status}"
        hint = (f"其他应付款已减少 {amt}，未还余额 {current['remaining_amount']}。"
                + ("已还清。" if advance.repayment_status == PersonalAdvanceStatus.PAID else ""))
    return OperationResult(
        operation=OperationType.CREATE, entity_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,
        entity_id=repayment.id, summary=summary, ai_hint=hint,
        data={"repayment": original, "advance": current}, changes=changes, success=True,
    ).to_dict()



def replay_personal_advance_repayment(db, account_id, advance_id, data):
    key = _repayment_bank_key(data)
    if not key:
        return None
    slip = db.query(models.BankTransaction).filter_by(
        account_id=account_id, client_request_id_l1=key).first()
    if slip is None:
        return None
    repayment = None
    if slip.source_type == EntityType.PERSONAL_ADVANCE_REPAYMENT.value:
        repayment = db.query(PersonalAdvanceRepayment).filter_by(
            account_id=account_id, id=slip.source_id, bank_transaction_id=slip.id).first()
    if (repayment is None or repayment.advance_id != advance_id
            or repayment.amount_l1 != data.amount
            or repayment.repayment_date_l1.date() != data.repayment_date
            or repayment.bank_account_id != data.bank_account_id
            or (repayment.description or "") != data.description):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"repayment_id": repayment.id, "details": "原请求号已登记，和本次偿还事实不同。本次未新增、未修改。"}
            if repayment is not None
            else {"details": "原请求号已登记，和本次偿还事实不同。本次未新增、未修改。"},
            ai_instruction="STOP_RETRYING. 先查原偿还记录与银行流水；改口或状态不明不要换号重记。",
        )
    advance = db.query(PersonalAdvance).filter_by(account_id=account_id, id=advance_id).first()
    if advance is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "个人垫付单", "order_id": advance_id})
    return _repayment_result(repayment, advance, replayed=True)



@dataclass
class RepayPersonalAdvance(Command):
    business_date_field = "data.repayment_date"  # 直接偿还生成新银行流水、凭证；幂等重放早于闸门
    advance_id: int = 0
    data: Optional[PersonalAdvanceRepaymentCreate] = None

    contract = CommandContract(
        validation=(ValidationCheck("actual_repayment_source",direct_source),),
        idempotency=IdempotencyDecl(key="data.request_id",
                                    source="本账本银行流水的偿还专属请求号及相符原单"),
        audit=lambda cmd,db,result:repayment_lifecycle_audit(db,cmd.account_id,result,operation="create"),
        impact=DIRECT_REPAYMENT_IMPACT,
    )

    def replay_if_already_applied(self, db):
        return replay_personal_advance_repayment(db, self.account_id, self.advance_id, self.data)



@register(RepayPersonalAdvance)
class RepayPersonalAdvanceHandler(CommandHandler):
    @writes(PersonalAdvanceRepayment.amount_l1)
    @writes(PersonalAdvanceRepayment.repayment_date_l1)
    @writes(PersonalAdvance.paid_amount_l4)
    def handle(self, cmd: RepayPersonalAdvance, db: Any) -> Any:
        from uow import begin_immediate

        account_id = cmd.account_id
        advance_id = cmd.advance_id
        data = cmd.data

        begin_immediate(db)
        original = cmd.replay_if_already_applied(db)
        if original is not None:
            return original

        advance = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_id,
            models.PersonalAdvance.account_id == account_id,
        ).with_for_update().first()
        if not advance:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "个人垫付单", "order_id": advance_id},
            )
        if advance.is_reversed:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"垫付单 #{advance_id} 已冲红，不可偿还"},
                ai_instruction="STOP_RETRYING. 该垫付单已冲红。",
            )

        repay_amount = validate_direct_repayment_amount(db, advance, data.amount)

        bank_account_id = require_repayment_bank(db, account_id, data.bank_account_id).id

        # 先创建 repayment 拿到 id，再创建 bank_transaction，避免后续 UPDATE BankTransaction
        # （BankTransaction 是真相源表，禁止 UPDATE）
        repayment = models.PersonalAdvanceRepayment(
            account_id=account_id,
            advance_id=advance_id,
            amount_l1=repay_amount,
            repayment_date_l1=datetime.combine(data.repayment_date, datetime.min.time()),
            bank_account_id=bank_account_id,
            bank_transaction_id=None,
            description=data.description,
            allocation_status=RepaymentAllocationStatus.PENDING,
            is_reversed=False,
        )
        db.add(repayment)
        db.flush()

        bank_tx = BankEngine(db, account_id).record_transaction(
            bank_account_id=bank_account_id,
            transaction_type=TransactionType.OUTFLOW,
            amount=repay_amount,
            transaction_date=datetime.combine(data.repayment_date, datetime.min.time()),
            description=f"偿还个人垫付: {advance.advancer_name} {advance.advance_no} {data.description}".strip(),
            # 偿还垫付是往来借款性质的现金流，#216 需求方拍定归筹资活动
            business_kind=FlowBusinessKind.PERSONAL_ADVANCE_REPAYMENT,
            source_type=EntityType.PERSONAL_ADVANCE_REPAYMENT.value,
            source_id=repayment.id,
            client_request_id_l1=_repayment_bank_key(data),
        )
        repayment.bank_transaction_id = bank_tx.id

        post_journal(db, account_id, EntityType.PERSONAL_ADVANCE_REPAYMENT, {
            "amount": repay_amount,
            "date": data.repayment_date.isoformat(),
            "bank_account_id": bank_account_id,
            "partner_id": None,
            "partner_type": "advancer",
            "source_model": EntityType.PERSONAL_ADVANCE_REPAY.value,
            "source_id": repayment.id,
        })

        # 直接偿还同样落一条分配明细（#305）：归属真相源只有分配明细一处，
        # 避免与分配命令产生两套真相；台账派生列随之重算
        create_allocation_row(db, account_id, repayment, advance, repay_amount)
        derive_advance_ledger(db, advance)
        sync_allocation_status(db, repayment)

        db.refresh(repayment)
        db.refresh(advance)
        return _repayment_result(repayment, advance)



def _unallocated_result(repayment, summary: str, ai_hint: str) -> dict:
    from schemas import PersonalAdvanceRepaymentOut

    return OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,
        entity_id=repayment.id,
        summary=summary,
        ai_hint=ai_hint,
        data={"repayment": PersonalAdvanceRepaymentOut.model_validate(repayment).model_dump()},
        changes={"other_payable": {"amount": f"-{repayment.amount_l1}"}},
        success=True,
    ).to_dict()



def _audit_unallocated_bank_repayment(cmd, db, result):
    if result["data"].get("idempotent"):
        return ()
    return (AuditRecord("create", EntityType.PERSONAL_ADVANCE_REPAYMENT.value,
                        result["entity_id"], result["summary"],
                        business_source={"model": EntityType.BANK_ENTRY.value,
                                         "source_id": cmd.data.bank_transaction_id}),)



def _unallocated_repayment_date(cmd, db):
    tx = get_bank_transaction(db, cmd.account_id, cmd.data.bank_transaction_id) if cmd.data else None
    if tx is None:
        return None
    existing = active_repayment(db, tx)
    if existing is not None and existing.advance_id is None:
        return None  # exact original association replay
    return tx.transaction_date_l1



@dataclass
class CreateUnallocatedRepayment(Command):
    business_date_field = _unallocated_repayment_date
    period_closed_action = "确认银行流水偿还凭证"
    """关联一条已登记的支出流水生成待分配偿还凭证（借 2241 / 贷 1002）。

    流水是已发生的银行事实：只补总账侧凭证，不新建 BankTransaction，也不回填流水的
    来源两列（流水表不可 UPDATE）。金额、日期、银行账户一律取流水真相源。
    垫付台账不推进，未还合计与 2241 总账余额的差额由读侧显式展示为待分配偿还款。
    """
    data: Optional[UnallocatedRepaymentCreate] = None
    contract = CommandContract(
        validation=(ValidationCheck("canonical_unallocated_bank_source", lambda cmd, db:
            resolve_unallocated_bank_source(db, cmd.account_id, cmd.data.bank_transaction_id)),),
        audit=_audit_unallocated_bank_repayment, impact=UNALLOCATED_REPAYMENT_IMPACT,
    )



@register(CreateUnallocatedRepayment)
class CreateUnallocatedRepaymentHandler(CommandHandler):
    @writes(PersonalAdvanceRepayment.amount_l1)
    @writes(PersonalAdvanceRepayment.repayment_date_l1)
    def handle(self, cmd: CreateUnallocatedRepayment, db: Any) -> Any:
        account_id = cmd.account_id
        tx_id = cmd.data.bank_transaction_id

        tx, existing = resolve_unallocated_bank_source(db, account_id, tx_id)
        if existing:
            result = _unallocated_result(
                existing,
                summary=f"银行流水 #{tx_id} 已生成待分配偿还凭证，返回原记录",
                ai_hint="该流水已关联待分配偿还凭证，未重复记账、未新建银行支出。",
            )
            result["data"]["idempotent"] = True
            return result

        repay_amount = _d(tx.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
        repayment = models.PersonalAdvanceRepayment(
            account_id=account_id,
            advance_id=None,
            amount_l1=repay_amount,
            repayment_date_l1=tx.transaction_date_l1,
            bank_account_id=tx.bank_account_id,
            bank_transaction_id=tx.id,
            description=cmd.data.description,
            allocation_status=RepaymentAllocationStatus.PENDING,
            is_reversed=False,
        )
        db.add(repayment)
        db.flush()

        post_journal(db, account_id, EntityType.PERSONAL_ADVANCE_REPAYMENT, {
            "amount": repay_amount,
            "date": tx.transaction_date_l1.date().isoformat(),
            "bank_account_id": tx.bank_account_id,
            "partner_id": None,
            "partner_type": "advancer",
            "source_model": EntityType.PERSONAL_ADVANCE_REPAY.value,
            "source_id": repayment.id,
        })

        db.refresh(repayment)
        return _unallocated_result(
            repayment,
            summary=f"待分配偿还凭证已生成，金额 {repay_amount}，关联银行流水 #{tx.id}",
            ai_hint=(
                f"其他应付款已减少 {repay_amount}，银行流水与银行余额原样未动（未新建支出）。"
                "该笔尚未分配到具体垫付单，垫付台账未还合计不变，差额以待分配偿还款显式展示。"
            ),
        )

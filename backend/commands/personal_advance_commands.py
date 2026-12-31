"""个人垫付 Command + Handler

原 routers/personal_advances.py 中的 4 个写端点下沉到本模块，
router 只负责 HTTP 解析 + dispatch。
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any, Optional

import models
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_repayment import UNALLOCATED_REPAYMENT_IMPACT
from commands.impact_repayment_lifecycle import (DIRECT_REPAYMENT_IMPACT, ALLOCATION_IMPACT, REVERSE_REPAYMENT_IMPACT,
    direct_source, allocation_source, allocation_days, reversal_source)
from commands.impact_linked_advance_close import LINKED_ADVANCE_CLOSE_IMPACT, actual_close
from commands.impact_advance_create import ADVANCE_CREATE_IMPACT, prepare_advance, advance_journal_source
from commands.impact_advance_reverse import ADVANCE_REVERSE_IMPACT
from engine_bank import BankEngine
from enums import FlowBusinessKind, PersonalAdvanceStatus, RepaymentAllocationStatus, TransactionType
from errors import BusinessError, ErrorCode
from finance_integration import post_journal, reverse_journal, require_reversal_move
from lineage import writes
from operation_result import EntityType, OperationResult, OperationType
from schemas import (
    PersonalAdvanceCreate,
    PersonalAdvanceRepaymentCreate,
    RepaymentAllocationCreate,
    UnallocatedRepaymentCreate,
)
from services.personal_advance_link import link_existing_payment
from services.bank_source import (active_repayment, get_bank_transaction,
                                  require_bank_source_status, reject_linked)
from services.payable_status import recalculate_payment_status
from source_ref import SourceRef
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from account_codes import TAX_LATE_FEE_EXPENSE
from models import (
    PersonalAdvance,
    PersonalAdvanceRepayment,
    PersonalAdvanceRepaymentAllocation,
)


def _repayment_lifecycle_audit(cmd,db,result):
    identity=result["entity_id"]
    r=db.query(models.PersonalAdvanceRepayment).filter_by(account_id=cmd.account_id,id=identity).first()
    if r is None:raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"偿还原次审计来源不存在"})
    operation="reverse" if type(cmd).__name__.startswith("Reverse") else "create"
    return (AuditRecord(operation,EntityType.PERSONAL_ADVANCE_REPAYMENT.value,identity,result["summary"]),)


def _compute_status(amount: Decimal, paid: Decimal) -> str:
    """根据 amount 和 paid_amount 计算还款状态"""
    amount = _d(amount)
    paid = _d(paid)
    if paid <= 0:
        return PersonalAdvanceStatus.UNPAID
    if paid >= amount:
        return PersonalAdvanceStatus.PAID
    return PersonalAdvanceStatus.PARTIAL


# ═══════════════════════════════════════════════════════════
# 0. 分配明细派生 — paid_amount_l4 / repayment_status / allocation_status
# ═══════════════════════════════════════════════════════════

def _advance_allocated_total(db: Any, account_id: int, advance_id: int) -> Decimal:
    from crud.personal_advances import active_allocated_for_advance
    return active_allocated_for_advance(db, account_id, advance_id)


def _repayment_unallocated(db: Any, repayment) -> Decimal:
    from crud.personal_advances import repayment_unallocated_total
    return repayment_unallocated_total(db, repayment)


@writes(PersonalAdvance.paid_amount_l4)
def derive_advance_ledger(db: Any, advance) -> None:
    """按分配明细活跃行重算垫付单的 paid_amount_l4 与 repayment_status。

    明细归属的唯一真相源是分配明细表（#305）：已还金额=活跃分配行合计，
    台账列只是派生镜像；分配、回滚、红冲偿还后都必须走到这里。
    """
    paid = _advance_allocated_total(db, advance.account_id, advance.id)
    advance.paid_amount_l4 = paid
    advance.repayment_status = _compute_status(advance.amount, paid)


@writes(PersonalAdvanceRepaymentAllocation.amount_l1)
def create_allocation_row(db: Any, account_id: int, repayment, advance, amount: Decimal):
    """写入一条分配明细（活跃行），来源引用指向该偿还记录。调用方负责先校验。"""
    amount = _d(amount).quantize(Q2, rounding=ROUND_HALF_UP)
    ref = SourceRef.document(EntityType.PERSONAL_ADVANCE_REPAYMENT, repayment.id)
    row = PersonalAdvanceRepaymentAllocation(
        account_id=account_id,
        repayment_id=repayment.id,
        advance_id=advance.id,
        amount_l1=amount,
        source_type=ref.source_type,
        source_id=ref.source_id,
        is_reversed=False,
    )
    db.add(row)
    db.flush()
    return row


def rollback_repayment_allocations(db: Any, repayment) -> list:
    """红冲偿还/整体回滚：该偿还的全部活跃分配明细翻 is_reversed，返回受影响垫付单。

    翻位后立即 flush：会话 autoflush 关闭时，紧随其后的派生求和必须读到回滚后的
    活跃行集合，不得读到回滚前的旧值。
    """
    rows = db.query(PersonalAdvanceRepaymentAllocation).filter(
        PersonalAdvanceRepaymentAllocation.repayment_id == repayment.id,
        PersonalAdvanceRepaymentAllocation.account_id == repayment.account_id,
        PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).all()
    for row in rows:
        row.is_reversed = True
        row.reversed_at = datetime.now()
    if rows:
        db.flush()
    return rows


def sync_allocation_status(db: Any, repayment) -> None:
    """按剩余待分配额推进 allocation_status：分完转 allocated，有剩余回 pending"""
    if _repayment_unallocated(db, repayment) <= 0:
        repayment.allocation_status = RepaymentAllocationStatus.ALLOCATED
    else:
        repayment.allocation_status = RepaymentAllocationStatus.PENDING
    # Persist derived totals and status in this transaction before callers refresh either row.
    db.flush()


def _derive_advances(db: Any, account_id: int, advance_ids) -> list:
    """对一批垫付单重算派生台账，去重并刷新后返回 ORM 对象"""
    advances = []
    for advance_id in dict.fromkeys(advance_ids):
        advance = db.query(PersonalAdvance).filter(
            PersonalAdvance.id == advance_id,
            PersonalAdvance.account_id == account_id,
        ).first()
        if advance is not None:
            derive_advance_ledger(db, advance)
            advances.append(advance)
    return advances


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


# ═══════════════════════════════════════════════════════════
# 1. CreatePersonalAdvance — 创建垫付单
# ═══════════════════════════════════════════════════════════

def _advance_creation_day(cmd, db):
    data = cmd.data
    if data is None or data.payment_id is not None or data.purchase_order_id is not None:
        return None  # 原源补建不改原会计事实；专属SOURCE_RECONSTRUCTION校验真实日期来源
    return data.advance_date


@dataclass
class CreatePersonalAdvance(Command):
    business_date_field = _advance_creation_day
    data: Optional[PersonalAdvanceCreate] = None
    settled_entity_type: Optional[str] = None
    settled_entity_id: Optional[int] = None

    contract = CommandContract(
        impact=ADVANCE_CREATE_IMPACT,
        validation=(ValidationCheck("real_advance_source", prepare_advance),),
        audit=lambda cmd, db, result: (AuditRecord(operation="create",
            entity_type=EntityType.PERSONAL_ADVANCE.value,entity_id=result["entity_id"],detail=result["summary"]),),
    )


@register(CreatePersonalAdvance)
class CreatePersonalAdvanceHandler(CommandHandler):
    @writes(PersonalAdvance.amount_l1)
    @writes(PersonalAdvance.advance_date_l1)
    @writes(PersonalAdvance.paid_amount_l4)
    def handle(self, cmd: CreatePersonalAdvance, db: Any) -> Any:
        from crud.personal_advances import generate_advance_no

        account_id = cmd.account_id
        data = cmd.data
        prepared = prepare_advance(cmd, db)

        if data.payment_id is not None:
            from schemas import PersonalAdvanceOut

            payment = db.query(models.Payment).filter(
                models.Payment.id == data.payment_id,
                models.Payment.account_id == account_id,
            ).first()
            if not payment:
                raise BusinessError(
                    code=ErrorCode.PAYMENT_NOT_FOUND,
                    data={"payment_id": data.payment_id},
                )
            advance = link_existing_payment(
                db, account_id, payment,
                advancer_name=data.advancer_name,
                amount=data.amount,
                advance_date=data.advance_date,
                description=data.description,
            )
            if payment.settled_entity_type in (EntityType.EXPENSE.value, EntityType.PURCHASE_ORDER.value):
                recalculate_payment_status(
                    db, account_id, payment.settled_entity_type, payment.settled_entity_id)
            db.refresh(advance)
            out = PersonalAdvanceOut.model_validate(advance).model_dump()
            return OperationResult(
                operation=OperationType.CREATE,
                entity_type=EntityType.PERSONAL_ADVANCE,
                entity_id=advance.id,
                summary=f"已为付款单 #{payment.id} 补建垫付明细 {advance.advance_no}",
                ai_hint=(f"垫付明细已关联付款单 #{payment.id}，未重复过账；"
                         f"偿还走 repay_personal_advance（垫付单 #{advance.id}），"
                         f"冲红请走 reverse_payment（付款单 #{payment.id}）。"),
                data=out,
                changes={
                    "advance_id": advance.id,
                    "advance_no": advance.advance_no,
                    "linked_payment_id": payment.id,
                    "note": "补建明细未新增凭证，2241 余额不变",
                },success=True).to_dict()

        if data.purchase_order_id is not None:
            from schemas import PersonalAdvanceOut
            from services.personal_advance_link import link_existing_purchase

            order = db.query(models.PurchaseOrder).filter(
                models.PurchaseOrder.id == data.purchase_order_id,
                models.PurchaseOrder.account_id == account_id,
            ).first()
            if not order:
                raise BusinessError(
                    code=ErrorCode.ORDER_NOT_FOUND,
                    data={"order_type": "采购单", "order_id": data.purchase_order_id},
                )
            advance = link_existing_purchase(
                db, account_id, order,
                advancer_name=data.advancer_name,
                amount=data.amount,
                advance_date=data.advance_date,
                description=data.description,
            )
            db.refresh(advance)
            out = PersonalAdvanceOut.model_validate(advance).model_dump()
            return OperationResult(
                operation=OperationType.CREATE,
                entity_type=EntityType.PERSONAL_ADVANCE,
                entity_id=advance.id,
                summary=f"已为采购单 #{order.id} 补建垫付明细 {advance.advance_no}",
                ai_hint=(f"垫付明细已关联采购单 #{order.id}，未重复过账；"
                         f"偿还走 repay_personal_advance（垫付单 #{advance.id}），"
                         f"冲红请先录红字进项发票再冲红原采购发票或取消采购单。"),
                data=out,
                changes={
                    "advance_id": advance.id,
                    "advance_no": advance.advance_no,
                    "linked_purchase_order_id": order.id,
                    "note": "补建明细未新增凭证，2241 余额不变",
                },success=True).to_dict()

        if data.debit_account_code.startswith("222"):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "税款垫付请通过缴税付款登记税种及所属期，不能直接新增垫付凭证"},
                ai_instruction="STOP_RETRYING. 请通过 create_payment（付款类型选缴税）登记税款及所属期。")

        advance_no = generate_advance_no(db, account_id)

        late_fee = data.debit_account_code == TAX_LATE_FEE_EXPENSE and data.business_nature == "tax_late_fee"
        advance = models.PersonalAdvance(
            account_id=account_id,
            advance_no=advance_no,
            advancer_name=data.advancer_name.strip(),
            amount_l1=_d(data.amount).quantize(Q2, rounding=ROUND_HALF_UP),
            advance_date_l1=datetime.combine(data.advance_date, datetime.min.time()),
            debit_account_code=data.debit_account_code,
            settled_entity_type="tax_late_fee" if late_fee else cmd.settled_entity_type,
            settled_entity_id=None if late_fee else cmd.settled_entity_id,
            description=data.description,
            image_url=data.image_url or "",
            repayment_status=PersonalAdvanceStatus.UNPAID,
            paid_amount_l4=Decimal("0"),
            is_reversed=False,
        )
        db.add(advance)
        db.flush()

        post_journal(db, account_id, EntityType.PERSONAL_ADVANCE.value,
            advance_journal_source(prepared, advance.id))

        if advance.settled_entity_type in (EntityType.PURCHASE_ORDER.value, EntityType.EXPENSE.value) and advance.settled_entity_id:
            recalculate_payment_status(
                db, account_id, advance.settled_entity_type, advance.settled_entity_id)


        from schemas import PersonalAdvanceOut
        db.refresh(advance)
        out = PersonalAdvanceOut.model_validate(advance).model_dump()

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PERSONAL_ADVANCE,
            entity_id=advance.id,
            summary=f"个人垫付单 {advance.advance_no} 创建成功，{advance.advancer_name} 垫付 {advance.amount}",
            ai_hint=f"已形成 {advance.amount} 其他应付款负债。偿还时调用 repay_personal_advance（垫付单 #{advance.id}）。",
            data=out,
            changes={
                "other_payable": {"amount": f"+{advance.amount}"},
                "advance_id": advance.id,
                "advance_no": advance.advance_no,
            },success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 2. RepayPersonalAdvance — 偿还垫付单
# ═══════════════════════════════════════════════════════════

def require_repayment_bank(db: Any, account_id: int, bank_account_id: Optional[int]):
    """新偿还只用已知银行；历史回查和既有流水分配不走这个入口。"""
    if type(bank_account_id) is not int or bank_account_id <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "手工现金未开放，未指定出款银行，本次未记账。"
                             "如果实际由银行出款，只确认本账本的实际出款账户；不要把现金改记银行。"},
            ai_instruction="STOP_RETRYING. 先核对实际资金来源；现金或不明先停，不默认账户、不重复提交。",
        )
    try:
        return BankEngine(db, account_id).require_account(bank_account_id)
    except BusinessError as error:
        if error.code != ErrorCode.BANK_ACCOUNT_NOT_FOUND:
            raise
        raise BusinessError(
            code=error.code,
            data={"bank_account_id": bank_account_id,
                  "details": "指定银行在本账本找不到，本次未记账。"},
            ai_instruction="STOP_RETRYING. 先核对本账本的真实出款银行；不要默认首户或改记现金。",
        ) from error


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
        audit=lambda cmd,db,result:_repayment_lifecycle_audit(cmd,db,result),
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

        repay_amount = _d(data.amount).quantize(Q2, rounding=ROUND_HALF_UP)
        allocated = _advance_allocated_total(db, account_id, advance.id)
        remaining = _d(advance.amount) - allocated
        if repay_amount > remaining:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"偿还金额 {repay_amount} 超过未还余额 {remaining}。"
                    f"垫付单 {advance.advance_no} 总额 {advance.amount}，已还 {allocated}。"},
                ai_instruction=(
                    f"STOP_RETRYING. 垫付单 #{advance_id} 最大可偿还金额为 {remaining}，"
                    f"请减少偿还金额。"
                ),
            )
        if repay_amount <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "偿还金额必须大于 0"},
            )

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
            transaction_type="outflow",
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


# ═══════════════════════════════════════════════════════════
# 3. ReversePersonalAdvance — 红冲垫付单
# ═══════════════════════════════════════════════════════════

@dataclass
class ReversePersonalAdvance(Command):
    business_date_field = _linked_advance_close_day
    advance_id: int = 0
    contract = CommandContract(
        impact=ADVANCE_REVERSE_IMPACT,
        validation=(ValidationCheck("actual_original_advance", lambda cmd, db: validate_advance_reverse(cmd,db)),),
        audit=lambda cmd, db, result: (AuditRecord(operation="reverse",entity_type=EntityType.PERSONAL_ADVANCE.value,
            entity_id=cmd.advance_id,detail=result["summary"]),),
    )


def validate_advance_reverse(cmd, db):
    account_id = cmd.account_id
    advance_id = cmd.advance_id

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
            data={"details": f"垫付单 #{advance_id} 已冲红，不可重复操作"},
            ai_instruction="STOP_RETRYING. 该垫付单已冲红。",
        )
    active_repayments = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).count()
    if active_repayments > 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付单 #{advance_id} 存在 {active_repayments} 笔未冲红的偿还记录，"
                f"请先红冲所有偿还记录后再红冲垫付单。"},
            ai_instruction=(
                f"STOP_RETRYING. 先调用 "
                f"reverse_personal_advance_repayment（垫付单 #{advance_id}，偿还记录 {{rid}}）"
                f"红冲所有偿还记录，再红冲垫付单。"
            ),
        )
    # 项目归集线引用了这张垫付单的凭证（借 4001/贷 2241）时不能直接冲红：
    # 冲红会把 4001 冲走，归集行却仍计未结转，台账与总账立刻脱节（#167）。
    from commands.project_commands import find_advance_collections

    collected_entries = find_advance_collections(db, account_id, advance_id)
    if collected_entries:
        entry = collected_entries[0]
        raise BusinessError(
            code=ErrorCode.PROJECT_ADVANCE_COLLECTED_CANNOT_REVERSE,
            data={"advance_no": advance.advance_no,
                  "project_name": entry.project.name,
                  "entry_id": entry.id},
        )

    if advance.settled_entity_type == EntityType.PAYMENT.value and advance.settled_entity_id:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付单 {advance.advance_no} 由付款单 #{advance.settled_entity_id} 自动生成，凭证属于付款单；请红冲付款单 #{advance.settled_entity_id}",
                  "payment_id": advance.settled_entity_id, "advance_id": advance_id},
            ai_instruction=f"STOP_RETRYING. 请冲红付款单 #{advance.settled_entity_id}，系统会同步标记该垫付明细。",
        )
    if advance.amount_l2 is not None and advance.settled_entity_type == EntityType.FIXED_ASSET.value and advance.settled_entity_id:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付单 {advance.advance_no} 由个人垫付建卡的固定资产 #{advance.settled_entity_id} 生成，"
                  f"2241 负债由资产采购凭证承载，明细无自有凭证；请删除该固定资产同步关账",
                  "fixed_asset_id": advance.settled_entity_id, "advance_id": advance_id},
            ai_instruction=f"STOP_RETRYING. 请删除固定资产 #{advance.settled_entity_id}，系统会同步关账该垫付明细。",
        )
    if advance.settled_entity_type == "expense_direct" and advance.settled_entity_id:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"该垫付明细属于费用 #{advance.settled_entity_id}，请冲红原费用"},
            ai_instruction=f"STOP_RETRYING. 请通过 reverse_expense（费用单 #{advance.settled_entity_id}）冲红费用。")
    if advance.settled_entity_type == EntityType.PURCHASE_ORDER.value and advance.settled_entity_id:
        source_order = db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == advance.settled_entity_id,
            models.PurchaseOrder.account_id == account_id,
        ).first()
        # 只有 2241 口径（个人垫付采购）的明细才引导去冲红采购；
        # 收件入口的公司采购垫付（代付 2202）保留原有的直接红冲行为。
        if source_order is not None and source_order.payment_method == "private_advance":
            linked_invoice = db.query(models.Invoice).filter(
                models.Invoice.account_id == account_id,
                models.Invoice.related_order_type == EntityType.PURCHASE_ORDER.value,
                models.Invoice.related_order_id == advance.settled_entity_id,
                models.Invoice.direction == "in",
            ).first()
            invoice_hint = f"（发票 {linked_invoice.invoice_no}）" if linked_invoice else ""
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"垫付单 {advance.advance_no} 由个人垫付采购单 #{advance.settled_entity_id} 自动生成，"
                      f"凭证属于采购单{invoice_hint}；请先录入红字进项发票，再冲红原采购发票或取消采购单",
                      "purchase_order_id": advance.settled_entity_id, "advance_id": advance_id},
                ai_instruction="STOP_RETRYING. 请冲红原采购发票或取消采购单，系统会同步标记该垫付明细。",
            )

    return advance


@register(ReversePersonalAdvance)
class ReversePersonalAdvanceHandler(CommandHandler):
    def handle(self, cmd: ReversePersonalAdvance, db: Any) -> Any:
        from schemas import PersonalAdvanceOut

        account_id,advance_id=cmd.account_id,cmd.advance_id
        advance=validate_advance_reverse(cmd,db)
        from services.personal_advance_link import posted_original_move
        original=posted_original_move(db,account_id,EntityType.PERSONAL_ADVANCE.value,advance_id)
        if original is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原垫付无唯一实际有效凭证，本次不得关闭"})
        actual_reversal=reverse_journal(db,account_id,EntityType.PERSONAL_ADVANCE.value,advance_id)
        if actual_reversal is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原垫付凭证未实际冲回，本次不得关闭"})

        advance.is_reversed = True
        advance.reversed_at = datetime.now()
        if advance.settled_entity_type in (EntityType.EXPENSE.value, EntityType.PURCHASE_ORDER.value) and advance.settled_entity_id:
            db.flush()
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


# ═══════════════════════════════════════════════════════════
# 4. ReversePersonalAdvanceRepayment — 红冲单笔偿还
# ═══════════════════════════════════════════════════════════

def _repayment_reverse_date(cmd, db):
    repayment = db.query(PersonalAdvanceRepayment).filter_by(
        account_id=cmd.account_id, id=cmd.repayment_id).first()
    if repayment is None:
        return None
    tx = get_bank_transaction(db, cmd.account_id, repayment.bank_transaction_id)
    from finance_integration import find_reversible_original_move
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
        audit=lambda cmd,db,result:_repayment_lifecycle_audit(cmd,db,result),impact=REVERSE_REPAYMENT_IMPACT)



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
        _derive_advances(db, account_id, [advance_id] + [row.advance_id for row in rolled])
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


# ═══════════════════════════════════════════════════════════
# 5. CreateUnallocatedRepayment — 关联已有流水生成待分配偿还凭证
# ═══════════════════════════════════════════════════════════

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


def resolve_unallocated_bank_source(cmd, db):
    tx_id = cmd.data.bank_transaction_id
    tx = get_bank_transaction(db, cmd.account_id, tx_id, lock=True)
    if tx is None:
        raise BusinessError(code=ErrorCode.BANK_TRANSACTION_NOT_FOUND,
                            data={"bank_transaction_id": tx_id})
    existing = active_repayment(db, tx)
    if existing is not None and existing.advance_id is None:
        authority = require_bank_source_status(db, tx, {"unallocated_repayment"})
        if {"entity_type": EntityType.PERSONAL_ADVANCE_REPAYMENT.value, "entity_id": existing.id} not in authority["source_refs"]:
            reject_linked(tx)
        return tx, existing
    require_bank_source_status(db, tx, {"unclaimed"})
    if tx.transaction_type != TransactionType.OUTFLOW:
        raise BusinessError(code=ErrorCode.BANK_TRANSACTION_NOT_OUTFLOW,
                            data={"bank_transaction_id": tx_id})
    return tx, None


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
        validation=(ValidationCheck("canonical_unallocated_bank_source", resolve_unallocated_bank_source),),
        audit=_audit_unallocated_bank_repayment, impact=UNALLOCATED_REPAYMENT_IMPACT,
    )


@register(CreateUnallocatedRepayment)
class CreateUnallocatedRepaymentHandler(CommandHandler):
    @writes(PersonalAdvanceRepayment.amount_l1)
    @writes(PersonalAdvanceRepayment.repayment_date_l1)
    def handle(self, cmd: CreateUnallocatedRepayment, db: Any) -> Any:
        account_id = cmd.account_id
        tx_id = cmd.data.bank_transaction_id

        tx, existing = resolve_unallocated_bank_source(cmd, db)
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


# ═══════════════════════════════════════════════════════════
# 6. ReverseUnallocatedRepayment — 红冲待分配偿还凭证
# ═══════════════════════════════════════════════════════════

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
        audit=lambda cmd,db,result:_repayment_lifecycle_audit(cmd,db,result),impact=REVERSE_REPAYMENT_IMPACT)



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
        _derive_advances(db, account_id, [row.advance_id for row in rolled])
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


# ═══════════════════════════════════════════════════════════
# 7. AllocateRepayment — 一笔偿还拆多行分配到垫付单（#305）
# ═══════════════════════════════════════════════════════════

@dataclass
class AllocateRepayment(Command):
    business_date_field = allocation_days  # 既有偿还及被分配垫付的真实原日期均须开放
    """把一笔偿还的金额拆分分配到多张垫付单，每行可部分金额。

    分配是纯归属动作：不产生凭证、不动 2241 总账、不新建银行流水；
    只写分配明细并把受影响垫付单的 paid_amount_l4 / repayment_status
    按明细重算，偿还记录的待分配额随之递减。
    """
    repayment_id: int = 0
    contract = CommandContract(validation=(ValidationCheck("actual_original_repayment",allocation_source),),
        audit=lambda cmd,db,result:_repayment_lifecycle_audit(cmd,db,result),impact=ALLOCATION_IMPACT)

    data: Optional[RepaymentAllocationCreate] = None


@register(AllocateRepayment)
class AllocateRepaymentHandler(CommandHandler):
    @writes(PersonalAdvance.paid_amount_l4)
    def handle(self, cmd: AllocateRepayment, db: Any) -> Any:
        from schemas import RepaymentAllocationOut

        account_id = cmd.account_id
        repayment_id = cmd.repayment_id

        repayment = db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.id == repayment_id,
            models.PersonalAdvanceRepayment.account_id == account_id,
        ).with_for_update().first()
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

        unallocated = _repayment_unallocated(db, repayment)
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
        advance_ids = [item.advance_id for item in items]
        if len(set(advance_ids)) != len(advance_ids):
            raise BusinessError(
                code=ErrorCode.ALLOCATION_DUPLICATE,
                data={"repayment_id": repayment_id,
                      "details": "一次分配里出现了重复的垫付单；同一偿还对同一垫付单只允许一条活跃明细"},
                ai_instruction="STOP_RETRYING. 请把同一垫付单的金额合并为一行后再提交。",
            )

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

        rows = []
        affected_ids = []
        for item in items:
            advance = db.query(models.PersonalAdvance).filter(
                models.PersonalAdvance.id == item.advance_id,
                models.PersonalAdvance.account_id == account_id,
            ).with_for_update().first()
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
                    data={"repayment_id": repayment_id, "advance_id": item.advance_id,
                          "allocation_id": duplicate.id},
                )
            allocated_amount = _advance_allocated_total(db, account_id, item.advance_id)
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
            rows.append(create_allocation_row(db, account_id, repayment, advance, item_amount))
            affected_ids.append(advance.id)

        advances = _derive_advances(db, account_id, affected_ids)
        sync_allocation_status(db, repayment)

        db.refresh(repayment)
        unallocated_after = _repayment_unallocated(db, repayment)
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
                "allocations": [RepaymentAllocationOut.model_validate(row).model_dump() for row in rows],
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


# ═══════════════════════════════════════════════════════════
# 8. ReverseRepaymentAllocation — 撤销一条分配明细（#305）
# ═══════════════════════════════════════════════════════════

@dataclass
class ReverseRepaymentAllocation(Command):
    business_date_field = allocation_days  # 既有偿还及被分配垫付的真实原日期均须开放
    """撤销一条分配明细：翻 is_reversed 保留审计轨迹，不物理删行。

    分配从未产生凭证，撤销也不动总账；受影响垫付单的台账按明细重算，
    偿还记录的待分配额随之回升（回 pending）。
    """
    repayment_id: int = 0
    contract = CommandContract(validation=(ValidationCheck("actual_original_repayment",allocation_source),),
        audit=lambda cmd,db,result:_repayment_lifecycle_audit(cmd,db,result),impact=ALLOCATION_IMPACT)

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

        advances = _derive_advances(db, account_id, [allocation.advance_id])
        sync_allocation_status(db, repayment)

        db.refresh(allocation)
        db.refresh(repayment)
        unallocated_after = _repayment_unallocated(db, repayment)
        advance = advances[0] if advances else None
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
                "allocation": RepaymentAllocationOut.model_validate(allocation).model_dump(),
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

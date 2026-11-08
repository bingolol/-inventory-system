"""个人垫付 Command + Handler

原 routers/personal_advances.py 中的 4 个写端点下沉到本模块，
router 只负责 HTTP 解析 + dispatch。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

import models
from commands.base import Command, CommandHandler, register
from crud.base import log_op
from engine_bank import BankEngine
from enums import FlowBusinessKind, PersonalAdvanceStatus, TransactionType
from errors import BusinessError, ErrorCode
from finance_integration import post_journal, reverse_journal
from lineage import writes
from operation_result import EntityType, OperationResult, OperationType
from schemas import (
    PersonalAdvanceCreate,
    PersonalAdvanceRepaymentCreate,
    UnallocatedRepaymentCreate,
)
from services.personal_advance_link import link_existing_payment
from services.payable_status import recalculate_payment_status
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from account_codes import ACCOUNTS_PAYABLE, TAX_LATE_FEE_EXPENSE
from models import PersonalAdvance, PersonalAdvanceRepayment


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
# 1. CreatePersonalAdvance — 创建垫付单
# ═══════════════════════════════════════════════════════════

@dataclass
class CreatePersonalAdvance(Command):
    data: Optional[PersonalAdvanceCreate] = None
    settled_entity_type: Optional[str] = None
    settled_entity_id: Optional[int] = None


@register(CreatePersonalAdvance)
class CreatePersonalAdvanceHandler(CommandHandler):
    @writes(PersonalAdvance.amount_l1)
    @writes(PersonalAdvance.advance_date_l1)
    @writes(PersonalAdvance.paid_amount_l4)
    def handle(self, cmd: CreatePersonalAdvance, db: Any) -> Any:
        from crud.personal_advances import generate_advance_no

        account_id = cmd.account_id
        data = cmd.data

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
            log_op(db, account_id, "create", EntityType.PERSONAL_ADVANCE.value, advance.id,
                   f"补建个人垫付明细 {advance.advance_no} ← 付款单 #{payment.id}",
                   operator=cmd.operator)
            db.refresh(advance)
            out = PersonalAdvanceOut.model_validate(advance).model_dump()
            return OperationResult(
                operation=OperationType.CREATE,
                entity_type=EntityType.PERSONAL_ADVANCE,
                entity_id=advance.id,
                summary=f"已为付款单 #{payment.id} 补建垫付明细 {advance.advance_no}",
                ai_hint=(f"垫付明细已关联付款单 #{payment.id}，未重复过账；"
                         f"偿还走 POST /api/personal-advances/{advance.id}/repay，"
                         f"冲红请走 POST /api/payments/{payment.id}/reverse。"),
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
            log_op(db, account_id, "create", EntityType.PERSONAL_ADVANCE.value, advance.id,
                   f"补建个人垫付明细 {advance.advance_no} ← 采购单 #{order.id}",
                   operator=cmd.operator)
            db.refresh(advance)
            out = PersonalAdvanceOut.model_validate(advance).model_dump()
            return OperationResult(
                operation=OperationType.CREATE,
                entity_type=EntityType.PERSONAL_ADVANCE,
                entity_id=advance.id,
                summary=f"已为采购单 #{order.id} 补建垫付明细 {advance.advance_no}",
                ai_hint=(f"垫付明细已关联采购单 #{order.id}，未重复过账；"
                         f"偿还走 POST /api/personal-advances/{advance.id}/repay，"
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
                ai_instruction="STOP_RETRYING. 请通过 POST /api/payments 登记税款及所属期。")

        debit_partner_id, debit_partner_type = None, 'advancer'
        if data.debit_account_code == ACCOUNTS_PAYABLE:
            from crud.business_settlement import payable_partner
            debit_partner_id, debit_partner_type = payable_partner(db, account_id,
                cmd.settled_entity_type, cmd.settled_entity_id)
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

        post_journal(db, account_id, EntityType.PERSONAL_ADVANCE.value, {
            "amount": advance.amount_l1,
            "debit_account_code": advance.debit_account_code,
            "date": data.advance_date.isoformat(),
            "partner_id": None,
            "partner_type": "advancer",
            'debit_partner_id': debit_partner_id,
            'debit_partner_type': debit_partner_type,
            "source_model": EntityType.PERSONAL_ADVANCE.value,
            "source_id": advance.id,
        })

        if advance.settled_entity_type in (EntityType.PURCHASE_ORDER.value, EntityType.EXPENSE.value) and advance.settled_entity_id:
            recalculate_payment_status(
                db, account_id, advance.settled_entity_type, advance.settled_entity_id)

        log_op(db, account_id, "create", EntityType.PERSONAL_ADVANCE.value, advance.id,
               f"创建个人垫付:{advance.advance_no} {advance.advancer_name} {advance.amount_l1}",
               operator=cmd.operator)

        from schemas import PersonalAdvanceOut
        db.refresh(advance)
        out = PersonalAdvanceOut.model_validate(advance).model_dump()

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PERSONAL_ADVANCE,
            entity_id=advance.id,
            summary=f"个人垫付单 {advance.advance_no} 创建成功，{advance.advancer_name} 垫付 {advance.amount_l1}",
            ai_hint=f"已形成 {advance.amount_l1} 其他应付款负债。偿还时调用 POST /api/personal-advances/{advance.id}/repay。",
            data=out,
            changes={
                "other_payable": {"amount": f"+{advance.amount_l1}"},
                "advance_id": advance.id,
                "advance_no": advance.advance_no,
            },success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 2. RepayPersonalAdvance — 偿还垫付单
# ═══════════════════════════════════════════════════════════

@dataclass
class RepayPersonalAdvance(Command):
    advance_id: int = 0
    data: Optional[PersonalAdvanceRepaymentCreate] = None


@register(RepayPersonalAdvance)
class RepayPersonalAdvanceHandler(CommandHandler):
    @writes(PersonalAdvanceRepayment.amount_l1)
    @writes(PersonalAdvanceRepayment.repayment_date_l1)
    @writes(PersonalAdvance.paid_amount_l4)
    def handle(self, cmd: RepayPersonalAdvance, db: Any) -> Any:
        from schemas import PersonalAdvanceOut, PersonalAdvanceRepaymentOut

        account_id = cmd.account_id
        advance_id = cmd.advance_id
        data = cmd.data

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
        remaining = _d(advance.amount_l1) - _d(advance.paid_amount_l4)
        if repay_amount > remaining:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"偿还金额 {repay_amount} 超过未还余额 {remaining}。"
                    f"垫付单 {advance.advance_no} 总额 {advance.amount_l1}，已还 {advance.paid_amount_l4}。"},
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

        bank_account_id = data.bank_account_id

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
            is_reversed=False,
        )
        db.add(repayment)
        db.flush()

        if bank_account_id is not None:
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

        advance.paid_amount_l4 = (_d(advance.paid_amount_l4) + repay_amount).quantize(Q2, rounding=ROUND_HALF_UP)
        advance.repayment_status = _compute_status(advance.amount_l1, advance.paid_amount_l4)

        log_op(db, account_id, "create", EntityType.PERSONAL_ADVANCE_REPAYMENT.value, repayment.id,
               f"偿还个人垫付 {advance.advance_no}: {repay_amount}", operator=cmd.operator)

        db.refresh(repayment)
        db.refresh(advance)
        out = PersonalAdvanceRepaymentOut.model_validate(repayment).model_dump()
        advance_out = PersonalAdvanceOut.model_validate(advance).model_dump()

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,
            entity_id=repayment.id,
            summary=(
                f"偿还个人垫付 {advance.advance_no} 成功，金额 {repay_amount}，"
                f"状态: {advance.repayment_status}"
            ),
            ai_hint=(
                f"其他应付款已减少 {repay_amount}，未还余额 "
                f"{advance_out['remaining_amount']}。"
                + ("已还清。" if advance.repayment_status == PersonalAdvanceStatus.PAID else "")
            ),
            data={"repayment": out, "advance": advance_out},
            changes={
                "other_payable": {"amount": f"-{repay_amount}"},
                "advance_id": advance_id,
                "repayment_status": advance.repayment_status,
                "remaining_amount": advance_out["remaining_amount"],
            },success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 3. ReversePersonalAdvance — 红冲垫付单
# ═══════════════════════════════════════════════════════════

@dataclass
class ReversePersonalAdvance(Command):
    advance_id: int = 0


@register(ReversePersonalAdvance)
class ReversePersonalAdvanceHandler(CommandHandler):
    def handle(self, cmd: ReversePersonalAdvance, db: Any) -> Any:
        from schemas import PersonalAdvanceOut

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
        active_repayments = db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.advance_id == advance_id,
            models.PersonalAdvanceRepayment.is_reversed == False,
        ).count()
        if active_repayments > 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"垫付单 #{advance_id} 存在 {active_repayments} 笔未冲红的偿还记录，"
                    f"请先红冲所有偿还记录后再红冲垫付单。"},
                ai_instruction=(
                    f"STOP_RETRYING. 先调用 "
                    f"POST /api/personal-advances/{advance_id}/repayments/{{rid}}/reverse "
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
                data={"details": f"垫付单 {advance.advance_no} 由付款单 #{advance.settled_entity_id} 自动生成，凭证属于付款单；请调用 POST /api/payments/{advance.settled_entity_id}/reverse",
                      "payment_id": advance.settled_entity_id, "advance_id": advance_id},
                ai_instruction=f"STOP_RETRYING. 请冲红付款单 #{advance.settled_entity_id}，系统会同步标记该垫付明细。",
            )
        if advance.settled_entity_type == EntityType.FIXED_ASSET.value and advance.settled_entity_id:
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
                ai_instruction=f"STOP_RETRYING. 请通过 POST /api/expenses/{advance.settled_entity_id}/reverse 冲红费用。")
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

        reverse_journal(db, account_id, EntityType.PERSONAL_ADVANCE.value, advance_id)

        advance.is_reversed = True
        advance.reversed_at = datetime.now()
        if advance.settled_entity_type in (EntityType.EXPENSE.value, EntityType.PURCHASE_ORDER.value) and advance.settled_entity_id:
            db.flush()
            recalculate_payment_status(
                db, account_id, advance.settled_entity_type, advance.settled_entity_id)

        log_op(db, account_id, "reverse", EntityType.PERSONAL_ADVANCE.value, advance_id,
               f"红冲个人垫付 {advance.advance_no}", operator=cmd.operator)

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
                "other_payable": {"amount": f"-{advance.amount_l1}"},
                "is_reversed": True,
            },success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 4. ReversePersonalAdvanceRepayment — 红冲单笔偿还
# ═══════════════════════════════════════════════════════════

@dataclass
class ReversePersonalAdvanceRepayment(Command):
    advance_id: int = 0
    repayment_id: int = 0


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
            models.PersonalAdvanceRepayment.advance_id == advance_id,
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

        advance = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_id,
            models.PersonalAdvance.account_id == account_id,
        ).with_for_update().first()
        if not advance:
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": "个人垫付单", "order_id": advance_id},
            )

        repay_amount = _d(repayment.amount_l1)

        if repayment.bank_transaction_id is not None:
            from commands.reversal_ops import reverse_bank_transaction
            reverse_bank_transaction(db, account_id, repayment.bank_transaction_id)

        reverse_journal(db, account_id, EntityType.PERSONAL_ADVANCE_REPAY.value, repayment_id)

        repayment.is_reversed = True
        repayment.reversed_at = datetime.now()

        new_paid = _d(advance.paid_amount_l4) - repay_amount
        if new_paid < 0:
            new_paid = Decimal("0")
        advance.paid_amount_l4 = new_paid.quantize(Q2, rounding=ROUND_HALF_UP)
        advance.repayment_status = _compute_status(advance.amount_l1, advance.paid_amount_l4)

        log_op(db, account_id, "reverse", EntityType.PERSONAL_ADVANCE_REPAYMENT.value, repayment_id,
               f"红冲偿还记录 #{repayment_id}: {repay_amount}", operator=cmd.operator)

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


@dataclass
class CreateUnallocatedRepayment(Command):
    """关联一条已登记的支出流水生成待分配偿还凭证（借 2241 / 贷 1002）。

    流水是已发生的银行事实：只补总账侧凭证，不新建 BankTransaction，也不回填流水的
    来源两列（流水表不可 UPDATE）。金额、日期、银行账户一律取流水真相源。
    垫付台账不推进，未还合计与 2241 总账余额的差额由读侧显式展示为待分配偿还款。
    """
    data: Optional[UnallocatedRepaymentCreate] = None


@register(CreateUnallocatedRepayment)
class CreateUnallocatedRepaymentHandler(CommandHandler):
    @writes(PersonalAdvanceRepayment.amount_l1)
    @writes(PersonalAdvanceRepayment.repayment_date_l1)
    def handle(self, cmd: CreateUnallocatedRepayment, db: Any) -> Any:
        account_id = cmd.account_id
        tx_id = cmd.data.bank_transaction_id

        tx = db.query(models.BankTransaction).filter(
            models.BankTransaction.id == tx_id,
            models.BankTransaction.account_id == account_id,
        ).with_for_update().first()
        if not tx:
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_NOT_FOUND,
                data={"bank_transaction_id": tx_id},
            )

        existing = db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.account_id == account_id,
            models.PersonalAdvanceRepayment.bank_transaction_id == tx_id,
            models.PersonalAdvanceRepayment.advance_id.is_(None),
            models.PersonalAdvanceRepayment.is_reversed == False,
        ).first()
        if existing:
            return _unallocated_result(
                existing,
                summary=f"银行流水 #{tx_id} 已生成待分配偿还凭证，返回原记录",
                ai_hint="该流水已关联待分配偿还凭证，未重复记账、未新建银行支出。",
            )

        if tx.source_type is not None:
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_ALREADY_LINKED,
                data={"bank_transaction_id": tx_id},
            )
        # 流水表无 is_reversed 列：冲红以「存在指向本流水的镜像行」为判据（reversal_ops 同口径）
        if db.query(models.BankTransaction.id).filter(
            models.BankTransaction.account_id == account_id,
            models.BankTransaction.source_type == EntityType.REVERSAL,
            models.BankTransaction.source_id == tx_id,
        ).first():
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_REVERSED,
                data={"bank_transaction_id": tx_id},
            )
        if tx.transaction_type != TransactionType.OUTFLOW:
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_NOT_OUTFLOW,
                data={"bank_transaction_id": tx_id},
            )

        repay_amount = _d(tx.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
        repayment = models.PersonalAdvanceRepayment(
            account_id=account_id,
            advance_id=None,
            amount_l1=repay_amount,
            repayment_date_l1=tx.transaction_date_l1,
            bank_account_id=tx.bank_account_id,
            bank_transaction_id=tx.id,
            description=cmd.data.description,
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

        log_op(db, account_id, "create", EntityType.PERSONAL_ADVANCE_REPAYMENT.value,
               repayment.id,
               f"待分配偿还凭证: 关联银行流水 #{tx.id} {repay_amount}", operator=cmd.operator)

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
    """红冲待分配偿还凭证：只冲凭证，不镜像银行流水。

    银行钱确实出去了，撤销的只是「这笔支出是偿还垫付」这个账务认定；流水原样保留，
    总账与流水模块的差额重新显式存在。指定了垫付单的偿还走 ReversePersonalAdvanceRepayment。
    """
    repayment_id: int = 0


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

        repay_amount = _d(repayment.amount_l1)
        reverse_journal(db, account_id, EntityType.PERSONAL_ADVANCE_REPAY.value, repayment_id)

        repayment.is_reversed = True
        repayment.reversed_at = datetime.now()

        log_op(db, account_id, "reverse", EntityType.PERSONAL_ADVANCE_REPAYMENT.value,
               repayment_id,
               f"红冲待分配偿还凭证 #{repayment_id}: {repay_amount}", operator=cmd.operator)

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

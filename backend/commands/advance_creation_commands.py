"""Create independent advances or reconstruct the advance link of verified original payment/purchase."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional
import models
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_advance_create import ADVANCE_CREATE_IMPACT, prepare_advance, advance_journal_source
from enums import PersonalAdvanceStatus
from errors import BusinessError, ErrorCode
from finance_integration import post_journal
from lineage import writes
from operation_result import EntityType, OperationResult, OperationType
from schemas import (
    PersonalAdvanceCreate,
)
from services.personal_advance_link import link_existing_payment
from services.payable_status import recalculate_payment_status
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from account_codes import TAX_LATE_FEE_EXPENSE
from models import (
    PersonalAdvance,
)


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

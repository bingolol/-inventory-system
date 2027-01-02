"""Payment commands: original payment replay and posting; source facts come from services.payment_entry."""

from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from commands import idempotency
from commands.base import Command, CommandHandler, register
from commands.contract import (
    AuditRecord,
    CommandContract,
    IdempotencyDecl,
    ValidationCheck,
)
from commands.impact_cash_reverse import CASH_REVERSE_IMPACT, replay_cash_reverse, validate_cash_reverse
from commands.impact_payment import PAYMENT_IMPACT
from commands.reversal_ops import reverse_single_payment
from domain.cash_request_facts import business_date as _business_date
from domain.cash_request_facts import money as _money
from domain.idempotency_keys import explicit_key as _explicit_idempotency_key
from domain.idempotency_keys import fingerprint as _fingerprint
from engine_bank import BankEngine
from enums import (
    PAYMENT_TAX_TYPE_LABELS,
    TransactionType,
    flow_business_kind_for_payment,
)
from errors import BusinessError, ErrorCode
from finance_integration import (
    post_journal,
)
from lineage import writes
from models import Payment
from operation_result import EntityType, OperationResult, OperationType
from schemas.payment import PaymentCreate, PaymentOut
from services.expense_payment_allocations import allocation_rows, create_payment_allocations
from services.payable_status import (
    recalculate_payment_status,
)
from services.payment_entry import AI_PAYMENT_FUNDING_CHECK, payment_journal_facts, prepare_payment
from services.cash_original_evidence import require_original_cash_evidence
from services.personal_advance_link import create_linked_advance, get_linked_advance, get_unique_linked_advance
from services.reversal_status import original_reversal_business_date, payment_is_reversed
from utils import to_decimal


def _audit_create_payment(cmd, db, result):
    payment = db.get(Payment, result["entity_id"])
    linked = get_linked_advance(db, cmd.account_id, payment.id)
    note = f"创建付款: {cmd.data.payment_type} {cmd.data.amount}"
    if linked:
        note += f"（垫付人 {linked.advancer_name}，垫付明细 {linked.advance_no}）"
    return (AuditRecord("create", EntityType.PAYMENT.value, payment.id, note),)


@dataclass
class CreatePayment(Command):
    data: Optional[PaymentCreate] = None
    # 仅 create_payment MCP 设置；不是 HTTP 入参，也不改变已存在的键规则。
    verify_ai_funding: bool = False
    # AI 收到跨北京日的显式时区时，保留原解析用于历史键只读比对。
    legacy_payment_date: Optional[date] = None

    business_date_field = "data.payment_date"

    contract = CommandContract(
        validation=(ValidationCheck("付款原始资金、核销对象、日期与税/工资/分摊事实", lambda cmd, db:
            prepare_payment(db, cmd.account_id, cmd.data, verify_ai_funding=cmd.operator == "ai" and cmd.verify_ai_funding)),),
        idempotency=IdempotencyDecl(
            key=lambda cmd, db: _payment_idempotency_key(cmd.data),
            source="显式 idempotency_key（或别名 client_request_id_l1）优先；未给时按"
                   "付款类型、核销对象、业务日期、金额、代扣税、付款方式、垫付人、"
                   "银行账户、税种属期与费用分摊派生内容指纹"),
        audit=_audit_create_payment, impact=PAYMENT_IMPACT,
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：同键重试返回首次付款（键家族/冲红判定由模块统一）。"""
        if self.data is None:
            return None
        verify_funding = self.operator == "ai" and self.verify_ai_funding
        existing_payment, effective_key = _resolve_payment_idempotency(db, self.account_id, self.data)
        if verify_funding and self.legacy_payment_date is not None:
            return _replay_payment_across_local_date(
                db, self.account_id, self.data, self.legacy_payment_date, existing_payment, effective_key)
        if existing_payment is not None:
            return _duplicate_payment_result(
                db, self.account_id, existing_payment, self.data, verify_ai_funding=verify_funding,
            )
        return None


def _allocation_key(data: PaymentCreate) -> list:
    return sorted(
        (item.expense_id, str(_money(item.amount)))
        for item in (data.expense_allocations or [])
    )


def _payment_idempotency_key(data: PaymentCreate) -> str:
    explicit = _explicit_idempotency_key(data)
    if explicit:
        return explicit
    fields = (
        data.payment_type,
        data.related_entity_type,
        data.related_entity_id,
        _business_date(data.payment_date).isoformat(),
        _money(data.amount),
        _money(data.withholding_tax_amount),
        data.payment_method,
        (data.advancer_name or "").strip(),
        data.bank_account_id or "",
        data.tax_type or "",
        data.tax_period or "",
    )
    # 只在确实带分摊时追加：无分摊请求保持原自动键，旧付款重试不会算成新键。
    if data.expense_allocations:
        fields += (tuple(_allocation_key(data)),)
    return _fingerprint(EntityType.PAYMENT.value, fields)


def _payment_payload_matches(db: Any, account_id: int, payment: Payment, data: PaymentCreate) -> bool:
    expected_tax_type = data.tax_type if data.payment_type == "tax" else None
    expected_tax_period = data.tax_period if data.payment_type == "tax" else None
    fields_match = (
        payment.payment_type == data.payment_type
        and payment.settled_entity_type == data.related_entity_type
        and payment.settled_entity_id == data.related_entity_id
        and _money(payment.amount_l1) == _money(data.amount)
        and _business_date(payment.payment_date_l1) == _business_date(data.payment_date)
        and payment.payment_method == data.payment_method
        and _money(payment.withholding_tax_amount_l1) == _money(data.withholding_tax_amount)
        and (payment.tax_type or None) == expected_tax_type
        and (payment.tax_period or None) == expected_tax_period
    )
    if not fields_match:
        return False
    stored_allocations = sorted(
        (row.expense_id, str(_money(row.amount_l1)))
        for row in allocation_rows(db, account_id, payment.id)
    )
    if stored_allocations != _allocation_key(data):
        return False
    linked = get_unique_linked_advance(db, account_id, payment.id)
    expected_name = (data.advancer_name or "").strip() or None
    if data.payment_method == "private_advance":
        return linked is not None and linked.advancer_name == expected_name
    return linked is None


def _resolve_payment_idempotency(db: Any, account_id: int, data: PaymentCreate):
    """显式原请求精确定位；只有自动内容指纹保留冲红后重录代际。"""
    key = _payment_idempotency_key(data)
    if _explicit_idempotency_key(data) is not None:
        return idempotency.resolve_explicit_cash_key(
            db, Payment, account_id, key, entity=EntityType.PAYMENT.value, label="付款",
            is_reversed=lambda row: payment_is_reversed(db, row))
    return idempotency.resolve_key_family(
        db, Payment, account_id, key,
        is_reversed=lambda row: payment_is_reversed(db, row))


def _duplicate_payment_result(db: Any, account_id: int, payment: Payment, data: PaymentCreate, *,
                              verify_ai_funding: bool = False):
    matches = _payment_payload_matches(db, account_id, payment, data)
    changed_bank = data.bank_account_id is not None and data.bank_account_id != payment.bank_account_id
    if changed_bank or (verify_ai_funding and not matches):
        field = "bank_account_id" if changed_bank else "idempotency_key"
        details = "付款账户与原付款不同" if changed_bank else "本次事实与原付款不同"
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"field": field, "payment_id": payment.id, "original_bank_account_id": payment.bank_account_id,
                  "details": f"{details}（原付款 #{payment.id}）；本次未新增或改动付款。"},
            ai_instruction="STOP_RETRYING. 同一笔付款的更正不是另一笔新付款。" + AI_PAYMENT_FUNDING_CHECK,
        )
    if not matches:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"付款唯一标识已被另一笔付款使用（原付款 #{payment.id}）；如为新付款请生成新的唯一标识",
                  "payment_id": payment.id},
            ai_instruction="STOP_RETRYING. 幂等键只能重放同一笔付款；新付款必须使用新的唯一标识。",
        )
    _move, _tx, linked, _day = require_original_cash_evidence(db, account_id, payment)
    payment_out = PaymentOut.model_validate(payment).model_dump()
    payment_out["expense_allocations"] = [
        {"expense_id": row.expense_id, "amount": row.amount_l1}
        for row in allocation_rows(db, account_id, payment.id)
    ]
    changes = {"idempotent_replay": True, "payment_id": payment.id}
    if linked:
        payment_out["personal_advance_id"] = linked.id
        payment_out["advancer_name"] = linked.advancer_name
        changes.update({"advance_id": linked.id, "advance_no": linked.advance_no})
    result = OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.PAYMENT,
        entity_id=payment.id,
        summary=f"付款重复提交，已返回原付款记录 #{payment.id}",
        ai_hint="检测到同一幂等键的重复提交，未新增付款、凭证或垫付明细。",
        data=payment_out,
        changes=changes,success=True).to_dict()
    result["_idempotent"] = True
    return result


def _replay_payment_across_local_date(db, account_id, data, raw_date, current_record, current_key):
    """北京时间跨日时，同时核对转换前后的键；不生成旧键的新世代。"""
    historical_data = data.model_copy(update={"payment_date": raw_date})
    historical, historical_key = _resolve_payment_idempotency(db, account_id, historical_data)
    if historical is not None and current_record is not None and current_record.id != historical.id:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"field": "payment_date", "payment_ids": [historical.id, current_record.id],
                  "details": "原日期和北京时间各有不同付款记录，本次未新增；请按凭据确认原付款。"},
            ai_instruction="STOP_RETRYING. 日期改写不能选择另一张付款。" + AI_PAYMENT_FUNDING_CHECK,
        )
    if historical is not None and (
        current_record is None or _business_date(historical.payment_date_l1) == _business_date(raw_date)
    ):
        result = _duplicate_payment_result(
            db, account_id, historical, historical_data, verify_ai_funding=True)
        result["_legacy_date_replay"] = True
        return result
    if current_record is not None:
        return _duplicate_payment_result(db, account_id, current_record, data, verify_ai_funding=True)
    if _explicit_idempotency_key(data) is None and (
            historical_key != _payment_idempotency_key(historical_data)
            or current_key != _payment_idempotency_key(data)):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"field": "payment_date", "status": "historical_payment_reversed",
                  "details": "相关日期对应的历史付款已冲红，本次未新增付款；请核对原单和流水。"},
            ai_instruction="STOP_RETRYING. 不用换日期或换键来自动重录已冲红付款。" + AI_PAYMENT_FUNDING_CHECK,
        )
    return None


@register(CreatePayment)
class CreatePaymentHandler(CommandHandler):
    @writes(Payment.amount_l1)
    @writes(Payment.withholding_tax_amount_l1)
    @writes(Payment.payment_date_l1)
    @writes(Payment.client_request_id_l1)
    def handle(self, cmd: CreatePayment, db: Any) -> Any:
        account_id = cmd.account_id
        data = cmd.data

        verify_funding = cmd.operator == "ai" and cmd.verify_ai_funding
        if verify_funding and cmd.legacy_payment_date is not None:
            from uow import begin_immediate

            # 写入前再次比较两个日期的键，不能把写锁前的只读未命中视为授权。
            begin_immediate(db)
            prior = cmd.replay_if_already_applied(db)
            if prior is not None:
                return prior
        existing_payment, idempotency_key = _resolve_payment_idempotency(
            db, account_id, data,
        )
        if existing_payment is not None:
            return _duplicate_payment_result(
                db, account_id, existing_payment, data, verify_ai_funding=verify_funding,
            )

        prepared = prepare_payment(db, account_id, data, verify_ai_funding=verify_funding)
        expense = prepared["expense"]
        purchase_order = prepared["purchase_order"]
        allocation_plan = prepared["allocation_plan"]
        private_advance = prepared["private_advance"]
        advancer_name = prepared["advancer_name"]
        bank_account_id = prepared["bank_account_id"]


        payment = Payment(
            account_id=account_id,
            payment_type=data.payment_type,
            # 核销对象（这笔付款冲的是哪张单）与来源（钱从哪条流水出去）是两个概念（§2.11）：
            # 这里写核销对象；来源在有银行流水时由下面的 bank_transaction 回填。
            settled_entity_type=data.related_entity_type,
            settled_entity_id=data.related_entity_id,
            amount_l1=to_decimal(data.amount),
            withholding_tax_amount_l1=to_decimal(data.withholding_tax_amount),
            payment_method=data.payment_method,
            payment_date_l1=data.payment_date,
            tax_type=data.tax_type if data.payment_type == "tax" else None,
            tax_period=data.tax_period if data.payment_type == "tax" else None,
            tax_declaration_id=prepared["tax_declaration_id"],
            bank_account_id=bank_account_id,
            description=data.description,
            idempotency_key=idempotency_key,
            client_request_id_l1=(getattr(data, "client_request_id_l1", None) or "").strip() or None,
        )
        db.add(payment)
        db.flush()

        if allocation_plan:
            # 先写分摊行：过账时自动核销按分摊解析出每个费用往来键。
            create_payment_allocations(db, account_id, payment, data.expense_allocations)

        if bank_account_id:
            # 经 BankEngine.record_transaction 统一入口写入（含行锁、透支校验、余额同步）
            bank_transaction = BankEngine(db, account_id).record_transaction(
                bank_account_id=bank_account_id,
                transaction_type=TransactionType.OUTFLOW,
                amount=data.amount,
                transaction_date=data.payment_date,
                description=f"付款: {data.description}",
                # 分类按业务事实派生（#216）：来源单据是固定资产/无形资产归投资，其余归经营
                business_kind=flow_business_kind_for_payment(payment.settled_entity_type),
                source_type=EntityType.PAYMENT.value,
                source_id=payment.id,
            )
            payment.bank_transaction_id = bank_transaction.id
            # 真来源＝这条银行流水；无流水（现金/私人垫付）时两列留 NULL，落显式缺口
            payment.source_type = EntityType.BANK_ENTRY.value
            payment.source_id = bank_transaction.id

        if data.payment_type == EntityType.EXPENSE.value and allocation_plan:
            for allocation_expense, _allocation_amount in allocation_plan:
                recalculate_payment_status(db, account_id, EntityType.EXPENSE.value, allocation_expense.id)
        elif expense and data.payment_type == EntityType.EXPENSE.value:
            recalculate_payment_status(db, account_id, EntityType.EXPENSE.value, expense.id)

        if purchase_order and data.payment_type == "purchase":
            recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, purchase_order.id)

        journal_source, debit_lines, debit_code = payment_journal_facts(db, account_id, data, prepared, payment.id)

        linked_advance = None
        if private_advance:
            advance_debit_code = debit_lines[0]["account_code"] if debit_lines else debit_code
            advance_desc = f"由付款单 #{payment.id} 生成"
            if data.payment_type == "tax":
                advance_desc += f"：{PAYMENT_TAX_TYPE_LABELS.get(data.tax_type, data.tax_type)} {data.tax_period}"
            if data.description:
                advance_desc += f"（{data.description}）"
            linked_advance = create_linked_advance(
                db, account_id, payment,
                advancer_name=advancer_name,
                debit_account_code=advance_debit_code,
                description=advance_desc,
            )

        post_journal(db, account_id, EntityType.PAYMENT.value, journal_source)

        db.flush()
        db.refresh(payment)

        changes = {}
        if private_advance:
            changes["other_payable"] = {"amount": f"+{data.amount}"}
        else:
            changes["cash"] = {"amount": f"-{data.amount}"}
        if expense and data.payment_type == EntityType.EXPENSE.value:
            if expense.payment_method == "private_advance":
                changes["other_payable"] = {"amount": f"-{data.amount}"}
            else:
                changes["payable"] = {"amount": f"-{data.amount}"}
        elif purchase_order and data.payment_type == "purchase":
            if purchase_order.payment_method == "private_advance":
                changes["other_payable"] = {"amount": f"-{data.amount}"}
            else:
                changes["payable"] = {"amount": f"-{data.amount}"}
        elif data.related_entity_type == EntityType.TAX_PAYABLE.value:
            # OperationResult.changes 是给人和助手读的展示型描述，全仓没有按键名消费的
            # 地方，因此这里不引用报表行字段键——改名报表行键不应改变操作回执。
            changes["tax_payable"] = {"amount": f"-{data.amount}"}
            changes["note"] = ("缴税:借应交税费,贷其他应付款(个人垫付),清负债不碰利润表"
                               if private_advance
                               else "缴税:借应交税费,贷银行存款,清负债不碰利润表")
        if linked_advance:
            changes["advance_id"] = linked_advance.id
            changes["advance_no"] = linked_advance.advance_no

        payment_out = PaymentOut.model_validate(payment).model_dump()
        if linked_advance:
            payment_out["personal_advance_id"] = linked_advance.id
            payment_out["advancer_name"] = linked_advance.advancer_name
        if allocation_plan:
            payment_out["expense_allocations"] = [
                {"expense_id": allocation_expense.id, "amount": allocation_amount}
                for allocation_expense, allocation_amount in allocation_plan
            ]

        ai_hint = "付款已完成，银行余额已减少。"
        if private_advance and linked_advance:
            ai_hint = (f"个人垫付付款已完成，形成其他应付款，不扣公司银行账户；"
                       f"垫付明细 {linked_advance.advance_no}（#{linked_advance.id}），"
                       f"偿还走 repay_personal_advance（垫付单 #{linked_advance.id}）。")
        if allocation_plan:
            ai_hint += f"已按分摊结清 {len(allocation_plan)} 张费用并逐条核销应付。"

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PAYMENT,
            entity_id=payment.id,
            summary=f"付款成功，金额 {data.amount}，类型 {data.payment_type}",
            ai_hint=ai_hint,
            data=payment_out,
            changes=changes,success=True).to_dict()


def _payment_reverse_date(cmd, db):
    return original_reversal_business_date(
        db, model=Payment, account_id=cmd.account_id, record_id=cmd.payment_id,
        date_attr="payment_date_l1", is_reversed=payment_is_reversed,
    )


def _audit_payment_reverse(cmd, db, result):
    reversal = db.get(Payment, result["reversal_id"])
    return (AuditRecord("reverse", EntityType.PAYMENT.value, cmd.payment_id, f"红冲原收付款: {reversal.amount_l1}"),)


@dataclass
class ReversePayment(Command):
    contract = CommandContract(validation=(ValidationCheck("原付款正向及原资金凭证唯一", validate_cash_reverse),),
        idempotency=IdempotencyDecl(key="payment_id", source="正向原付款+唯一反向实际资金凭证"),
        audit=_audit_payment_reverse, impact=CASH_REVERSE_IMPACT)

    def replay_if_already_applied(self, db):
        return replay_cash_reverse(self, db)

    business_date_field = _payment_reverse_date
    period_closed_action = "红冲付款"
    payment_id: Optional[int] = None


@register(ReversePayment)
class ReversePaymentHandler(CommandHandler):
    def handle(self, cmd: ReversePayment, db: Any) -> Any:
        account_id = cmd.account_id
        payment_id = cmd.payment_id

        reversal = reverse_single_payment(db, account_id, payment_id)
        if not reversal:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "付款记录", "order_id": payment_id})
        return {"status": "reversed", "reversal_id": reversal.id}

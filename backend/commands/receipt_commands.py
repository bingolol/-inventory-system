"""Receipt commands: original receipt replay and posting; source facts come from services.receipt_entry."""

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
from commands.impact_receipt import RECEIPT_IMPACT
from commands.reversal_ops import reverse_single_receipt
from domain.cash_request_facts import business_date as _business_date
from domain.cash_request_facts import money as _money
from domain.idempotency_keys import fingerprint as _fingerprint
from engine_bank import BankEngine
from enums import (
    ENUM_LABELS,
    FlowBusinessKind,
    TransactionType,
)
from errors import BusinessError, ErrorCode
from finance_integration import (
    post_journal,
)
from lineage import writes
from models import Receipt
from operation_result import EntityType, OperationResult, OperationType
from schemas.receipt import ReceiptCreate, ReceiptOut
from services.receipt_entry import prepare_receipt
from services.cash_original_evidence import require_original_cash_evidence
from services.receivable_status import recalculate_sale_order_status
from services.reversal_status import original_reversal_business_date, receipt_is_reversed
from utils import to_decimal


def _receipt_idempotency_key(data: ReceiptCreate) -> str:
    explicit = (data.idempotency_key or "").strip()
    if explicit:
        return f"key:{explicit}"
    return _fingerprint(EntityType.RECEIPT.value, (
        data.receipt_type,
        data.related_entity_type,
        data.related_entity_id,
        _business_date(data.receipt_date).isoformat(),
        _money(data.amount),
        data.receipt_method,
        data.bank_account_id or "",
    ))


def _receipt_payload_matches(receipt: Receipt, data: ReceiptCreate) -> bool:
    return (
        receipt.receipt_type == data.receipt_type
        and receipt.settled_entity_type == data.related_entity_type
        and receipt.settled_entity_id == data.related_entity_id
        and _money(receipt.amount_l1) == _money(data.amount)
        and _business_date(receipt.receipt_date_l1) == _business_date(data.receipt_date)
        and receipt.receipt_method == data.receipt_method
    )


def _resolve_receipt_idempotency(db: Any, account_id: int, data: ReceiptCreate):
    key = _receipt_idempotency_key(data)
    if key.startswith("key:"):
        return idempotency.resolve_explicit_cash_key(
            db, Receipt, account_id, key, entity=EntityType.RECEIPT.value, label="收款",
            is_reversed=lambda row: receipt_is_reversed(db, row),
            check_reversed=lambda row: _assert_receipt_replay_bank(row, data))
    return idempotency.resolve_key_family(
        db, Receipt, account_id, key,
        is_reversed=lambda row: receipt_is_reversed(db, row))


def _assert_receipt_replay_bank(receipt: Receipt, data: ReceiptCreate) -> None:
    # An old request may have omitted the account. An explicit change is never a replay.
    if data.bank_account_id is not None and data.bank_account_id != receipt.bank_account_id:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={
                "field": "bank_account_id",
                "receipt_id": receipt.id,
                "original_bank_account_id": receipt.bank_account_id,
                "details": f"本次指定的到账账户与原收款 #{receipt.id} 不同；未新增或改动记录。",
            },
            ai_instruction="STOP_RETRYING. 请核对原收款与到账凭据，不要换键重录同一笔。",
        )


def _duplicate_receipt_result(db, account_id, receipt: Receipt, data: ReceiptCreate):
    _assert_receipt_replay_bank(receipt, data)
    if not _receipt_payload_matches(receipt, data):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"幂等键已用于另一笔收款 #{receipt.id}，请使用新的幂等键"},
        )
    require_original_cash_evidence(db, account_id, receipt)
    result = OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.RECEIPT,
        entity_id=receipt.id,
        summary=f"重复提交已识别，返回原收款 #{receipt.id}",
        ai_hint="该收款已存在，未重复创建收款、凭证或银行流水。",
        data=ReceiptOut.model_validate(receipt).model_dump(),changes={}, success=True).to_dict()
    result["_idempotent"] = True
    return result


def replay_receipt_calendar(db, account_id: int, data: ReceiptCreate, normalized: Optional[ReceiptCreate]):
    """MCP 对两个可能日期的只读核对；正式跨日收款还会在写锁内重复此检查。"""
    def stop():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"field": "receipt_date", "details": "到账日或历史收款不明确。本次未新增，请核对实际到账日 YYYY-MM-DD。"},
            ai_instruction=("STOP_RETRYING. 先核对原单、历史收款及有无冲红。不得把数字当时间戳，"
                            "也不能自动换日期或换键重录。只核对仍不明确的北京时间到账日 YYYY-MM-DD。"
                            "先按原单及银行流水核实，不能据此断言以前未记账。"),
        )

    # 显式键可能指向任一日期；自动键按日期分别查。已冲红的键不能自动续代。
    variants = (data, normalized) if normalized is not None else (data,)
    seen = set()
    matches = {}
    for candidate in variants:
        key = _receipt_idempotency_key(candidate)
        if key in seen:
            continue
        seen.add(key)
        row, resolved = _resolve_receipt_idempotency(db, account_id, candidate)
        if row is None:
            if key.startswith("auto:") and resolved != key:
                stop()
            continue
        _assert_receipt_replay_bank(row, candidate)
        if row.receipt_date_l1 is None or row.amount_l1 is None:
            stop()
        fact = next((v for v in variants if _receipt_payload_matches(row, v)), None)
        if fact is None:
            stop()
        matches[row.id] = _duplicate_receipt_result(db, account_id, row, fact)
    if len(matches) > 1:
        stop()
    if matches:
        return next(iter(matches.values()))
    if normalized is None:
        stop()

    # 旧数据可能无键或曾用另一个请求号。跨日时同原单有可混淆的记录，先查清。
    days = {_business_date(data.receipt_date), _business_date(normalized.receipt_date)}
    rows = db.query(Receipt).filter(
        Receipt.account_id == account_id,
        Receipt.settled_entity_type == data.related_entity_type,
        Receipt.settled_entity_id == data.related_entity_id,
    ).all()
    for row in rows:
        if row.receipt_date_l1 is None or row.amount_l1 is None:
            stop()
        if row.receipt_date_l1.date() in days and abs(row.amount_l1) == data.amount:
            stop()
    return None


def _validate_receipt_source(cmd, db):
    prepare_receipt(db, cmd.account_id, cmd.data)


def _audit_receipt_source(cmd, db, result):
    from services.receivable_status import snapshot as receipt_status_snapshot
    detail = f"创建收款: {cmd.data.receipt_type} {cmd.data.amount}"
    sale = prepare_receipt(db, cmd.account_id, cmd.data)
    if sale is not None:
        current = receipt_status_snapshot(db, cmd.account_id, sale.id)
        if current and current.get("needs_review"):
            detail += (f"（销售单 #{current['order_id']} 存在退货但退货金额无法核对，"
                       f"累计已收 {current['received']}，收款状态待核）")
        elif current:
            detail += (f"（销售单 #{current['order_id']} 累计已收 {current['received']}，"
                       f"剩余应收 {current['remaining']}）")
    return (AuditRecord("create", EntityType.RECEIPT.value, result["entity_id"], detail),)


@dataclass
class CreateReceipt(Command):
    data: Optional[ReceiptCreate] = None
    # 仅 create_receipt MCP 包装设置；不属于 ReceiptCreate 入参或旧业务事实。
    verify_ai_invoice_link: bool = False
    legacy_receipt_date: Optional[date] = None  # 仅显式时区跨北京日保留旧日期

    business_date_field = "data.receipt_date"

    contract = CommandContract(
        validation=(ValidationCheck("canonical_receipt_source", _validate_receipt_source),),
        impact=RECEIPT_IMPACT,
        idempotency=IdempotencyDecl(
            key=lambda cmd, db: _receipt_idempotency_key(cmd.data),
            source="显式 idempotency_key 优先；未给时按收款类型、核销对象、收款日期、"
                   "金额、收款方式与银行账户派生内容指纹"),
        audit=_audit_receipt_source,
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：同键重试返回首次收款。"""
        if self.data is None:
            return None
        if self.operator == "ai" and self.verify_ai_invoice_link and self.legacy_receipt_date is not None:
            legacy = self.data.model_copy(update={"receipt_date": self.legacy_receipt_date})
            return replay_receipt_calendar(db, self.account_id, legacy, self.data)
        existing_receipt, _ = _resolve_receipt_idempotency(db, self.account_id, self.data)
        if existing_receipt is not None:
            return _duplicate_receipt_result(db, self.account_id, existing_receipt, self.data)
        return None


@register(CreateReceipt)
class CreateReceiptHandler(CommandHandler):
    @writes(Receipt.amount_l1)
    @writes(Receipt.receipt_date_l1)
    def handle(self, cmd: CreateReceipt, db: Any) -> Any:
        account_id = cmd.account_id
        data = cmd.data
        verify_invoice = cmd.operator == "ai" and cmd.verify_ai_invoice_link
        cross_day = verify_invoice and cmd.legacy_receipt_date is not None
        if cross_day or data.related_entity_type == EntityType.INVOICE.value:
            from uow import begin_immediate

            # 核对发票关联和跨日双键时，最终判定与写入不可拆开。
            begin_immediate(db)
            if cross_day:
                prior = cmd.replay_if_already_applied(db)
                if prior is not None:
                    return prior

        existing_receipt, idempotency_key = _resolve_receipt_idempotency(
            db, account_id, data,
        )
        if existing_receipt is not None:
            return _duplicate_receipt_result(db, account_id, existing_receipt, data)

        sale_order = prepare_receipt(db, account_id, data)
        receipt_snapshot = None

        receipt = Receipt(
            account_id=account_id,
            receipt_type=data.receipt_type,
            # 核销对象（这笔收款冲的是哪张单）与来源（钱从哪条流水进来）是两个概念（§2.11）：
            # 这里写核销对象；来源在有银行流水时由下面的 bank_transaction 回填。
            settled_entity_type=data.related_entity_type,
            settled_entity_id=data.related_entity_id,
            amount_l1=to_decimal(data.amount),
            receipt_method=data.receipt_method,
            receipt_date_l1=data.receipt_date,
            bank_account_id=data.bank_account_id,
            description=data.description,
            idempotency_key=idempotency_key,
        )
        db.add(receipt)
        db.flush()

        if data.bank_account_id:
            # 经 BankEngine.record_transaction 统一入口写入（含行锁、余额同步）
            bank_transaction = BankEngine(db, account_id).record_transaction(
                bank_account_id=data.bank_account_id,
                transaction_type=TransactionType.INFLOW,
                amount=data.amount,
                transaction_date=data.receipt_date,
                description=f"收款: {data.description}",
                # 收款（销售/其他经营收款）按业务事实归经营收付（#216）
                business_kind=FlowBusinessKind.PAYMENT_RECEIPT,
                source_type=EntityType.RECEIPT.value,
                source_id=receipt.id,
            )
            receipt.bank_transaction_id = bank_transaction.id
            # 真来源＝这条银行流水；无流水（现金/私人垫付）时两列留 NULL，落显式缺口
            receipt.source_type = EntityType.BANK_ENTRY.value
            receipt.source_id = bank_transaction.id

        if sale_order is not None:
            # Direct and invoice-linked receipts use the same verified order and customer.
            # Excess remains unapplied, never transferred to another order.
            receipt_snapshot = recalculate_sale_order_status(db, account_id, sale_order.id)

        journal_source = {
            "amount": to_decimal(data.amount),
            "date": data.receipt_date.strftime("%Y-%m-%d"),
            "partner_id": sale_order.customer_id if sale_order else None,
            "bank_account_id": data.bank_account_id,
            # BR-REV: 补 source_model/source_id，使 reverse_journal("receipt", receipt.id) 能定位原凭证
            "source_model": EntityType.RECEIPT.value,
            "source_id": receipt.id,
        }
        post_journal(db, account_id, EntityType.RECEIPT.value, journal_source)

        db.flush()
        db.refresh(receipt)

        ai_hint = "收款已完成，银行余额已增加。"
        if receipt_snapshot:
            received = receipt_snapshot["received"]
            if receipt_snapshot.get("needs_review"):
                ai_hint += (
                    f"销售单 #{receipt_snapshot['order_id']} 存在退货记录但退货金额无法核对"
                    f"（{receipt_snapshot['review_reason']}），累计已收 {received}，收款状态待核；"
                    "请先核对退货单、红字发票和库存冲回流水，不要按原单总额催收。"
                )
            else:
                total = receipt_snapshot["total"]
                ai_hint += (
                    f"销售单 #{receipt_snapshot['order_id']} 累计已收 {received}，"
                    f"应收合计 {total}，剩余应收 {receipt_snapshot['remaining']}，"
                    f"收款状态：{ENUM_LABELS['payment_status'][receipt_snapshot['status']]}。"
                )
                if received > total:
                    ai_hint += (f"本次多收 {received - total}，按预收保留在应收科目，"
                                "不会冲抵其他单据；请按应收核销计划继续处理。")
                elif receipt_snapshot["remaining"] > 0:
                    ai_hint += "本单仍有剩余应收，后续收款继续挂同一销售单。"

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.RECEIPT,
            entity_id=receipt.id,
            summary=f"收款成功，金额 {data.amount}，类型 {data.receipt_type}",
            ai_hint=ai_hint,
            data=ReceiptOut.model_validate(receipt).model_dump(),
            changes={"cash": {"amount": f"+{data.amount}"}},success=True).to_dict()


def _receipt_reverse_date(cmd, db):
    return original_reversal_business_date(
        db, model=Receipt, account_id=cmd.account_id, record_id=cmd.receipt_id,
        date_attr="receipt_date_l1", is_reversed=receipt_is_reversed,
    )


def _audit_receipt_reverse(cmd, db, result):
    reversal = db.get(Receipt, result["reversal_id"])
    return (AuditRecord("reverse", EntityType.RECEIPT.value, cmd.receipt_id, f"红冲原收付款: {reversal.amount_l1}"),)


@dataclass
class ReverseReceipt(Command):
    contract = CommandContract(validation=(ValidationCheck("原收款正向及原资金凭证唯一", validate_cash_reverse),),
        idempotency=IdempotencyDecl(key="receipt_id", source="正向原收款+唯一反向实际资金凭证"),
        audit=_audit_receipt_reverse, impact=CASH_REVERSE_IMPACT)

    def replay_if_already_applied(self, db):
        return replay_cash_reverse(self, db)

    business_date_field = _receipt_reverse_date
    period_closed_action = "红冲收款"
    receipt_id: Optional[int] = None


@register(ReverseReceipt)
class ReverseReceiptHandler(CommandHandler):
    def handle(self, cmd: ReverseReceipt, db: Any) -> Any:
        account_id = cmd.account_id
        receipt_id = cmd.receipt_id

        reversal = reverse_single_receipt(db, account_id, receipt_id)
        if not reversal:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "收款记录", "order_id": receipt_id})
        return {"status": "reversed", "reversal_id": reversal.id}

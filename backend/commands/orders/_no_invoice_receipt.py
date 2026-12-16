"""在一个事务内入账无票销售和一笔公司全额收款。"""
import hashlib
import json
from typing import Any

import models
from commands import idempotency
from commands.base import Command, CommandHandler, _assert_period_open, dispatch, register
from commands.cash_commands import CreateReceipt
from commands.confirmation import ConfirmationDecl
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from engine_bank import BankEngine
from enums import PaymentMethod
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from schemas.no_invoice_receipt import NoInvoiceSaleWithReceiptCreate
from schemas.receipt import ReceiptCreate
from uow import begin_immediate, unit_of_work
from utils.dataclass_compat import dataclass

from ._no_invoice_sale import (
    CreateNoInvoiceSale, _find_existing, _normalize_idempotency_key,
    _request_fingerprint, _require_customer,
)

_OPERATION = "record_atomic_receipt_request"
_KIND = "no_invoice_sale_with_receipt_request_v1"


def _fingerprint(data):
    canonical = json.dumps([
        _request_fingerprint(data.sale),
        data.receipt_date.isoformat(),
        data.bank_account_id,
        format(data.amount, ".2f"),
        PaymentMethod.COMPANY,
    ], separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _record_request(cmd, db, result):
    if result["idempotent_replay"]:
        return ()
    return (AuditRecord(
        operation=_OPERATION,
        entity_type=EntityType.SALE_ORDER.value,
        entity_id=result["sale_id"],
        detail="记录无票销售及公司全额收款原始请求摘要",
        business_source={
            "model": EntityType.SALE_ORDER.value, "kind": _KIND,
            "fingerprint": _fingerprint(cmd.data), "original": result,
        },
    ),)


def _bad(details, *, code=ErrorCode.VALIDATION_ERROR):
    return BusinessError(code=code, data={"details": details})


def _validate(cmd, db):
    data = cmd.data
    _normalize_idempotency_key(data.sale.idempotency_key)
    customer = _require_customer(db, cmd.account_id, data.sale.customer_id)
    bank = BankEngine(db, cmd.account_id).require_account(data.bank_account_id)
    book = db.get(models.Account, cmd.account_id)
    if book is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

    # 展示名来自选中账本的已核验记录，不纳入请求/幂等摘要，不读取银行账号。
    cmd.approval_book_name = _approval_label(book.name)
    cmd.approval_customer_name = _approval_label(customer.name)
    cmd.approval_bank_name = _approval_label(bank.bank_name)


def _approval_label(value):
    clean = " ".join((value or "").split())
    if not clean:
        raise _bad("待批准的账本、客户和到账账户必须有可核对的名称")
    return f"{clean[:99]}…" if len(clean) > 100 else clean


@dataclass(kw_only=True)
class CreateNoInvoiceSaleWithReceipt(Command):
    data: NoInvoiceSaleWithReceiptCreate = None
    business_date_field = "data.sale.business_date"

    contract = CommandContract(
        validation=(ValidationCheck("确认客户、账户及业务键", _validate),),
        idempotency=IdempotencyDecl(
            key="data.sale.idempotency_key",
            source="同账本同键且销售、收款原始事实一致才返回同一张销售单及收款单",
        ),
        audit=_record_request,
        confirmation=ConfirmationDecl(
            summary=("账本「{approval_book_name}」：无票销售和公司全额收款，"
                     "客户「{approval_customer_name}」(#{buyer_id})，销售日 {sale_day}、到账日 {receipt_day}，"
                     "含税全款 {approval_amount} 元，到账「{approval_bank_name}」(#{bank_account_id})"),
            require_all_operators=True,
        ),
    )

    @property
    def buyer_id(self):
        return self.data.sale.customer_id

    @property
    def sale_day(self):
        return self.data.sale.business_date.date()

    @property
    def receipt_day(self):
        return self.data.receipt_date.date()

    @property
    def approval_amount(self):
        return format(self.data.amount, ".2f")

    def replay_if_already_applied(self, db: Any):
        if self.data is None:
            return None
        key = _normalize_idempotency_key(self.data.sale.idempotency_key)
        order = _find_existing(db, self.account_id, key)
        if order is None:
            return None
        # 普通无票销售已用同键时不是本业务的重放，绝不补挂一笔收款。
        rows = db.query(models.OperationLog.business_source).filter_by(
            account_id=self.account_id, entity_type=EntityType.SALE_ORDER.value,
            entity_id=order.id, operation=_OPERATION,
        ).all()
        sources = [source for (source,) in rows
                   if isinstance(source, dict) and source.get("kind") == _KIND]
        if len(sources) != 1 or sources[0].get("fingerprint") != _fingerprint(self.data):
            raise _bad(f"幂等键已对应销售单 #{order.id}，原整笔请求无法核对或事实不一致；请先核对原单，不要换键重录",
                       code=ErrorCode.DUPLICATE_ENTRY)
        return {**sources[0]["original"], "idempotent_replay": True}


@register(CreateNoInvoiceSaleWithReceipt)
class _Handler(CommandHandler):
    def handle(self, cmd, db):
        # 批准令牌消费在独立连接中，拿账务写锁必须在原生确认闸通过之后。
        begin_immediate(db)
        replay = cmd.replay_if_already_applied(db)
        if replay is not None:
            return replay
        return _post_pair(cmd, db)


def _post_pair(cmd, db):
    scope = {"account_id": cmd.account_id, "operator": cmd.operator}
    data = cmd.data
    sale = dispatch(CreateNoInvoiceSale(data=data.sale, **scope), db)["data"]
    if sale["idempotent_replay"]:
        raise _bad("幂等键已被销售单使用；请核对原单", code=ErrorCode.DUPLICATE_ENTRY)
    if sale["total_price"] != data.amount:
        raise _bad("实际到账金额必须与系统含税销售合计完全相等；未登记销售或收款")
    key = "no-invoice-full:" + hashlib.sha256(
        _normalize_idempotency_key(data.sale.idempotency_key).encode()).hexdigest()
    if idempotency.find_by_key(db, models.Receipt, cmd.account_id, key) is not None:
        raise _bad("派生收款键已被占用；此请求未入账，请先核对原收款", code=ErrorCode.DUPLICATE_ENTRY)
    receipt = dispatch(CreateReceipt(data=ReceiptCreate(
        sale_order_id=sale["sale_id"],
        amount=data.amount,
        receipt_method=PaymentMethod.COMPANY,
        receipt_date=data.receipt_date,
        bank_account_id=data.bank_account_id,
        idempotency_key=key,
        description="无票销售全额到账",
    ), **scope), db)["data"]
    return {
        "sale_id": sale["sale_id"], "order_no": sale["order_no"],
        "receipt_id": receipt["id"], "bank_transaction_id": receipt["bank_transaction_id"],
        "bank_account_id": data.bank_account_id, "amount": format(data.amount, ".2f"),
        "idempotent_replay": False,
    }


def preview_no_invoice_sale_with_receipt(cmd, db):
    """仅返回可见业务事实；临时主键、凭证和流水永不逃出预演。"""
    with unit_of_work(db):
        replay = cmd.replay_if_already_applied(db)
        if replay is not None:
            return replay
        _assert_period_open(cmd, db)
        _validate(cmd, db)
        with db.begin_nested() as trial:
            try:
                _post_pair(cmd, db)
            finally:
                trial.rollback()
        return {
            "status": "preview",
            "account_id": cmd.account_id,
            "account_name": cmd.approval_book_name,
            "buyer_id": cmd.data.sale.customer_id,
            "customer_name": cmd.approval_customer_name,
            "bank_account_name": cmd.approval_bank_name,
            "sale_date": cmd.data.sale.business_date.isoformat(),
            "receipt_date": cmd.data.receipt_date.isoformat(),
            "bank_account_id": cmd.data.bank_account_id,
            "amount": format(cmd.data.amount, ".2f"),
        }

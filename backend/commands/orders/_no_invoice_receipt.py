"""在一个事务内入账无票销售和一笔公司全额收款。"""
import hashlib
import json
from typing import Any
from unicodedata import category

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
from services.no_invoice_receipt_status import current_atomic_receipt_state
from uow import begin_immediate, command_batch_scope, unit_of_work
from utils.dataclass_compat import dataclass

from ._impact import NO_INVOICE_PAIR_IMPACT
from ._no_invoice_sale import (
    CreateNoInvoiceSale, _find_existing, _normalize_idempotency_key,
    _request_fingerprint, _require_customer, request_date_text,
)

_OPERATION = "record_atomic_receipt_request"
_KIND = "no_invoice_sale_with_receipt_request_v1"
_APPROVAL_SUMMARY_MAX = 500
_APPROVAL_SHOWN_ITEMS = 3


def _fingerprint(data):
    canonical = json.dumps([
        _request_fingerprint(data.sale),
        request_date_text(data.receipt_date),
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
            "fingerprint": _fingerprint(cmd.data),
            "original": {key: value for key, value in result.items() if key != "current"},
        },
    ),)


def _bad(details, *, code=ErrorCode.VALIDATION_ERROR):
    return BusinessError(code=code, data={"details": details})


def _validate(cmd, db):
    data = cmd.data
    if cmd.receipt_day < cmd.sale_day:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "到账日早于销售日，可能是预收款。这一入口不能登记，本次未入账。",
                  "field": "receipt_date", "sale_date": cmd.sale_day.isoformat(),
                  "receipt_date": cmd.receipt_day.isoformat()},
            ai_instruction=("STOP_RETRYING. 先核对实际销售日、到账日及原收款；"
                            "确属销售前收款就保留原日期，核对预收款处理，不要改日期、换键或当成销售后收款重录。"),
        )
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
    cmd.approval_items = _verified_sale_items(db, cmd.account_id, data.sale.items)
    cmd.approval_item_code = _sale_item_code(cmd.approval_items)
    date_label = (f"销售/到账日 {cmd.sale_day}" if cmd.sale_day == cmd.receipt_day
                  else f"销售日 {cmd.sale_day}、到账日 {cmd.receipt_day}")
    heading = (f"账本「{cmd.approval_book_name}」：无票销售，含税全款 {cmd.approval_amount} 元；"
               f"客户「{cmd.approval_customer_name}」(#{cmd.buyer_id})，{date_label}，"
               f"到账「{cmd.approval_bank_name}」(#{data.bank_account_id})")
    if data.sale.tax_rate is not None:
        # 仅标注用户填入值，不能把填入值说成系统最终采用的税率。
        entered = format((data.sale.tax_rate * 100).normalize(), "f")
        heading += f"；填入税率 {entered}%"
    cmd.approval_summary = heading + _approval_item_summary(
        cmd.approval_items, cmd.approval_item_code, _APPROVAL_SUMMARY_MAX - len(heading))


def _approval_label(value):
    clean = " ".join("".join(
        " " if category(c).startswith("C") or c in "「」；" else c
        for c in (value or "")
    ).split())
    if not clean:
        raise _bad("待批准的账本、客户和到账账户必须有可核对的名称")
    return f"{clean[:99]}…" if len(clean) > 100 else clean


def _product_label(value):
    # 只展示商品名称，不使用说明/备注；清理控制字符和会打断卡片分项的标点。
    clean = " ".join("".join(
        " " if category(c).startswith("C") or c in "「」；" else c
        for c in (value or "")
    ).split())
    return clean[:100] or "未命名商品"


def _verified_sale_items(db, account_id, rows):
    product_ids = sorted({row.product_id for row in rows})
    names = {}
    # 分批以兼容 SQLite 较低的绑定变量上限；只读当前账本的 ID 和名称。
    for start in range(0, len(product_ids), 500):
        names.update(db.query(models.Product.id, models.Product.name)
            .filter(models.Product.account_id == account_id,
                    models.Product.id.in_(product_ids[start:start + 500])).all())
    items = []
    for row in rows:
        if row.product_id not in names:
            raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND, data={"product_id": row.product_id})
        items.append({
            "product_id": row.product_id,
            "product_name": _product_label(names[row.product_id]),
            "quantity": row.quantity,
            # 保留成交单价的真实精度；小数位不能按总额的两位精度取整。
            "gross_unit_price": format(row.gross_unit_price.normalize(), "f"),
        })
    return items


def _sale_item_code(items):
    # 只作折叠明细的核对提示；令牌和幂等继续绑定完整原业务数据。
    facts = sorted((line["product_id"], line["quantity"], line["gross_unit_price"]) for line in items)
    return hashlib.sha256(json.dumps(facts, separators=(",", ":")).encode()).hexdigest()[:10]


def _approval_item_summary(items, code, budget):
    prefix = "；明细（数量×含税单价）："

    def label(item):
        name = item["product_name"]
        if len(name) > 24:
            name = f"{name[:23]}…"
        return (f'「{name}」#{item["product_id"]}：'
                f'{item["quantity"]}×{item["gross_unit_price"]}元')

    # 卡片只占有限长度；完整已核验商品、数量和单价由预演返回。
    for shown in range(min(len(items), _APPROVAL_SHOWN_ITEMS), -1, -1):
        visible = "；".join(label(item) for item in items[:shown])
        omitted = len(items) - shown
        if not omitted:
            candidate = prefix + visible
        else:
            tail = f"另 {omitted} 项见预演（明细码 {code}）"
            candidate = prefix + (f"{visible}；" if visible else "") + tail
        if len(candidate) <= budget:
            return candidate
    return "；完整明细见预演"


@dataclass(kw_only=True)
class CreateNoInvoiceSaleWithReceipt(Command):
    data: NoInvoiceSaleWithReceiptCreate = None
    business_date_field = "data.sale.business_date"

    contract = CommandContract(
        validation=(ValidationCheck("确认客户、商品、账户及业务键", _validate),),
        idempotency=IdempotencyDecl(
            key="data.sale.idempotency_key",
            source="同账本同键且销售、收款原始事实一致才返回同一张销售单及收款单",
        ),
        audit=_record_request,
        impact=NO_INVOICE_PAIR_IMPACT,
        confirmation=ConfirmationDecl(
            summary="{approval_summary}",
            require_all_operators=True,
            reuse_exact_pending=True,
        ),
    )

    @property
    def buyer_id(self):
        return self.data.sale.customer_id

    @property
    def sale_day(self):
        return self.data.sale.business_date

    @property
    def receipt_day(self):
        return self.data.receipt_date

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
        original = sources[0]["original"]
        return {**original, "idempotent_replay": True,
                "current": current_atomic_receipt_state(db, self.account_id, order, original)}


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
    result = {
        "sale_id": sale["sale_id"], "order_no": sale["order_no"],
        "receipt_id": receipt["id"], "bank_transaction_id": receipt["bank_transaction_id"],
        "bank_account_id": data.bank_account_id, "amount": format(data.amount, ".2f"),
        "idempotent_replay": False,
    }
    order = db.query(models.SaleOrder).filter_by(account_id=cmd.account_id, id=sale["sale_id"]).one()
    return {**result, "current": current_atomic_receipt_state(db, cmd.account_id, order, result)}


def preview_no_invoice_sale_with_receipt(cmd, db):
    """仅返回可见业务事实；临时主键、凭证和流水永不逃出预演。"""
    with unit_of_work(db):
        # 预演也会在保存点内暂写单据号和凭证。先串行拿写锁，避免并发预演
        # 读到旧 WAL 快照后升级锁失败。预演 UoW 完整退出后，才可走独立确认闸。
        begin_immediate(db)
        replay = cmd.replay_if_already_applied(db)
        if replay is not None:
            return replay
        _assert_period_open(cmd, db)
        _validate(cmd, db)
        with command_batch_scope(db):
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
            "items": cmd.approval_items,
            "items_check_code": cmd.approval_item_code,
            "approval_summary": cmd.approval_summary,
        }

"""无票销售命令 — 不开发票的真实销售（个体户/小规模常见）

无票销售按**实际成交含税金额**确认收入，会计与税法口径一致：
- 不生成 Invoice，不伪造发票号，票号列保持为空；
- 含税成交额按业务日期所属身份的征收率价税分离：不含税收入进 6001，
  销项税进 222103（小规模）或 222101（一般纳税人）；
- 库存走 InventoryEngine.outbound，COGS 锁定 unit_cost_l2，与发票驱动销售同一套；
- 幂等键在命令层校验：同键且原请求事实一致才返回原销售单，不新增订单/库存/凭证。

OrderIntake 的「必须由发票驱动」防线不动：本命令显式传 allow_no_invoice=True，
与发票路径互斥；直接 CreateOrder / POST /api/sales 仍被拒。
"""

import hashlib
import json
import logging

from utils.dataclass_compat import dataclass
from decimal import Decimal
from typing import Any, List, Optional

import models
from commands import idempotency
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl,ValidationCheck
from crud.base import log_op
from crud.products import get_product
from enums import NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES, OrderSourceKind, TaxpayerType
from errors import BusinessError, ErrorCode
from uow import commit_audit_side_record
from lineage import reads
from operation_result import EntityType, OperationResult, OperationType
from services.no_invoice_receipt_status import (
    current_order_state, make_original_receipt, original_request_history, read_original_receipt,
)
from policy.taxpayer_context import context_for_date
from policy.vat_facts import resolve_small_scale_vat_policy
from schemas.order import NoInvoiceSaleCreate
from utils import Q2
from utils.price import MONEY_QUANT, ROUND_HALF_UP, line_amount_from, split_amounts

from ._lifecycle import OrderLifecycle
from ._impact import NO_INVOICE_SALE_IMPACT


logger = logging.getLogger("inventory")

_REQUEST_HISTORY = "record_request"
_REQUEST_SOURCE = "no_invoice_sale_request_v1"


def request_date_text(value) -> str:
    """幂等摘要沿用旧版时间戳形状，历史同键请求才能继续回读。"""
    return f"{value.isoformat()}T00:00:00"


def _request_fingerprint(data: NoInvoiceSaleCreate) -> str:
    """保留用户确认的原请求事实摘要，不用之后可变的收款状态推测原请求。"""
    facts = {
        "customer_id": data.customer_id,
        "business_date": request_date_text(data.business_date),
        "payment_status": data.payment_status,
        "items": sorted(
            (row.product_id, row.quantity, format(row.gross_unit_price.normalize(), "f"))
            for row in data.items
        ),
        "tax_rate": format(data.tax_rate.normalize(), "f") if data.tax_rate is not None else None,
        "evidence": (data.evidence or "").strip() or None,
        "notes": data.notes,
    }
    canonical = json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _record_original_request(cmd, _db, result):
    """记录同一事务中的原请求摘要，不改销售单、凭证或已有历史。"""
    if result["data"]["idempotent_replay"]:
        return ()
    return (AuditRecord(
        operation=_REQUEST_HISTORY,
        entity_type=EntityType.SALE_ORDER.value,
        entity_id=result["entity_id"],
        detail="记录无票销售原始请求摘要",
        business_source={
            "model": EntityType.SALE_ORDER.value,
            "kind": _REQUEST_SOURCE,
            "fingerprint": _request_fingerprint(cmd.data),
            "original_receipt": result["data"]["original_receipt"],
        },
    ),)


def _require_matching_request(db: Any, cmd, existing: models.SaleOrder) -> None:
    source = original_request_history(db, cmd.account_id, EntityType.SALE_ORDER.value, existing.id)
    fingerprint = source.get("fingerprint") if source else None
    if fingerprint == _request_fingerprint(cmd.data):
        return
    reason = "无法核对原请求事实" if fingerprint is None else "本次请求事实与原单不一致"
    raise BusinessError(
        code=ErrorCode.DUPLICATE_ENTRY,
        data={"details": f"幂等键已对应无票销售单 #{existing.id}；{reason}，没有新增订单",
              "sale_order_id": existing.id},
        ai_instruction=("STOP_RETRYING. 先用 get_sale_order 核对原单和用户确认的业务事实。"
                        "不要为同一笔业务更换幂等键或重新入账。"),
    )


def _require_initial_payment_status(data: NoInvoiceSaleCreate) -> None:
    """销售创建没有收款事实，已收/部分收只能逐笔核销后由收款记录派生。"""
    if data.payment_status in NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES:
        return
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={
            "field": "payment_status",
            "allowed_values": list(NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES),
            "details": "无票销售创建只登记应收，不能直接标记已收款或部分收款；收款状态由关联的实际收款决定。",
        },
        ai_instruction=(
            "STOP_RETRYING. 先查本账本原单和收款，沿用已核实的客户、销售日、到账日、金额和账户；"
            "只集中问仍不明确的事实，不猜账户。同一业务勿换幂等键重录。"
            "已有销售单只用 create_receipt 关联原单尚未登记的实收，不另开单。"
            "新单已核实客户，且一笔全额到本账本一个公司账户时，优先用 "
            "create_no_invoice_sale_with_receipt（sale.payment_status=unpaid，指定 bank_account_id）"
            "先预演；只看或暂缓就停，否则发一张应用确认卡，不另问口头确认。"
            "部分、分次或多账户到账不套全额工具；新单先预演应收，确认后只开一单，再逐笔关联实际收款。"
        ),
    )


def _normalize_idempotency_key(raw: Optional[str]) -> str:
    """必填校验留在本域（文案按无票销售写）；空串归一化走幂等模块。"""
    key = idempotency.normalize_key(raw)
    if not key:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "无票销售必须提供 idempotency_key（幂等键），用于重试去重"},
            ai_instruction="STOP_RETRYING. 同一笔无票销售重试时必须沿用同一个 idempotency_key。",
        )
    return key


def _find_existing(db: Any, account_id: int, idempotency_key: str):
    """按 (账本, 幂等键) 查已落库的无票销售单；未命中返回 None。"""
    return idempotency.find_by_key(db, models.SaleOrder, account_id, idempotency_key)


def _require_customer(db: Any, account_id: int, customer_id: Optional[int]):
    """客户可空（散客）；填了就必须属于当前账本。"""
    if customer_id is None:
        return None
    customer = db.query(models.Customer).filter(
        models.Customer.id == customer_id,
        models.Customer.account_id == account_id,
    ).first()
    if customer is None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"客户不存在或不属于当前账本：customer_id={customer_id}"},
        )
    return customer


def needs_explicit_sale_rate(db, account, business_date):
    """无票销售按交易日身份决定是否由用户指定税率。"""
    return context_for_date(db, account, business_date).taxpayer_type == TaxpayerType.GENERAL


def _resolve_tax_rate(db: Any, account: models.Account, business_date,
                      explicit_rate: Optional[Decimal]) -> Decimal:
    # 身份与政策取档都按 date 比较。
    ref_date = business_date.date() if hasattr(business_date, "date") else business_date
    if not needs_explicit_sale_rate(db, account, ref_date):
        # 小规模纳税人含税销售额 ÷ (1 + 征收率)；减按征收的优惠按业务日期取档。
        policy = resolve_small_scale_vat_policy(ref_date)
        return policy.reduced_rate
    if explicit_rate is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "tax_rate", "field_label": "无票销售适用税率"},
            ai_instruction=("STOP_RETRYING. 一般纳税人无票销售没有默认征收率，"
                            "必须按商品适用税率显式传 tax_rate。"),
        )
    return explicit_rate


def prepare_sale_lines(db, account_id, business_date, rows, explicit_rate):
    """按原销售日期解析身份和适用税率。"""
    account = db.get(models.Account, account_id)
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)
    rate = _resolve_tax_rate(db, account, business_date, explicit_rate)
    return _build_items(db, account_id, rows, rate)


def _build_items(db: Any, account_id: int, rows, tax_rate: Decimal):
    """把「含税成交单价」拆成不含税单价与销项税额。

    返回 (items, total_tax)：销项税按行拆分后累加，与整单税额同一口径；
    不含税单价保留 6 位，intake 再按 数量 × 单价 取整到分。
    """
    items: List[dict] = []
    total_tax = Decimal("0")
    for row in rows:
        product = get_product(db, account_id, row.product_id)
        if product is None:
            raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND,
                                data={"product_id": row.product_id})
        gross = line_amount_from(row.quantity, row.gross_unit_price)
        net, tax = split_amounts(gross, tax_rate)
        total_tax += tax
        # 行净额直接取拆分结果，避免大数量乘回六位单价产生尾差。
        net_unit_price = (net / Decimal(row.quantity)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP)
        items.append({
            "product_id": row.product_id,
            "quantity_l1": row.quantity,
            "unit_price_l1": net_unit_price,
            "gross_unit_price_l1": row.gross_unit_price,
            "net_amount": net,
            "tax_rate_l1": tax_rate,
        })
    return items, total_tax.quantize(Q2, rounding=ROUND_HALF_UP)


def _order_payload(db, order: models.SaleOrder, *, replay: bool) -> dict:
    kind = EntityType.SALE_ORDER.value
    original = read_original_receipt(db, order, kind) if replay else make_original_receipt(order, kind)
    return {
        "sale_id": order.id,
        "order_no": order.order_no,
        "source_type": order.source_type,
        "customer_id": order.customer_id,
        "total_price": order.total_price_l1,
        "tax_amount": order.tax_amount_l1,
        "payment_status": order.payment_status,
        "idempotent_replay": replay,
        "original_receipt": original,
        "current": current_order_state(db, order, kind),
    }


def validate_no_invoice_sale(cmd,db):
    data=cmd.data
    _normalize_idempotency_key(data.idempotency_key)
    _require_initial_payment_status(data)
    _require_customer(db,cmd.account_id,data.customer_id)
    items,tax=prepare_sale_lines(db,cmd.account_id,data.business_date,data.items,data.tax_rate)
    OrderLifecycle._sale_intake.validate_lines(db,cmd.account_id,items)
    return items,tax


@dataclass(kw_only=True)
class CreateNoInvoiceSale(Command):
    business_date_field = "data.business_date"
    period_closed_action = "新增销售"
    data: NoInvoiceSaleCreate = None

    contract = CommandContract(
        validation=(ValidationCheck("实际客户、商品、收款状态及销售业务事实",validate_no_invoice_sale),),
        idempotency=IdempotencyDecl(
            key="data.idempotency_key",
            source="无票销售输入契约的 idempotency_key（必填）：同账本同键且原请求事实一致"
                   "才重放，不重复出库与过账"),
        audit=_record_original_request,
        replay_audit=lambda cmd, db, result: _audit_replay(cmd, db, result),
        impact=NO_INVOICE_SALE_IMPACT,
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：同键重试返回首次销售单（装配与 handler 共用）。"""
        if self.data is None:
            return None
        _require_initial_payment_status(self.data)
        key = idempotency.normalize_key(self.data.idempotency_key)
        if not key:
            return None
        return _idempotent_replay(db, self, key)


def _audit_replay(cmd, db, result):
    return (AuditRecord(
        operation="create", entity_type=EntityType.SALE_ORDER.value, entity_id=result["entity_id"],
        detail=(f"无票销售幂等命中（键 {idempotency.normalize_key(cmd.data.idempotency_key)}）：返回原单 "
                f"{result['data']['order_no']}，未新增订单/库存/凭证"),
    ),)


def _idempotent_replay(db: Any, cmd, idempotency_key: str):
    """幂等命中装配：钩子与 handler 回退共用同一份实现，不新增任何记录。"""
    existing = _find_existing(db, cmd.account_id, idempotency_key)
    if existing is None:
        return None
    _require_matching_request(db, cmd, existing)
    return OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.SALE_ORDER,
        entity_id=existing.id,
        summary=f"无票销售单 {existing.order_no} 已存在（幂等键命中），沿用首次结果",
        ai_hint=("检测到相同 idempotency_key 的无票销售单；本次为重复提交，"
                 "旧记录缺原回执则先核对；current 是原单当前状态，可能已冲红。未新增订单、库存或凭证。"),
        data=_order_payload(db, existing, replay=True),
        changes={"idempotent_replay": True}, success=True).to_dict()


@register(CreateNoInvoiceSale)
class CreateNoInvoiceSaleHandler(CommandHandler):
    @reads(models.Product.track_inventory_l3)
    def handle(self, cmd: CreateNoInvoiceSale, db: Any) -> dict:
        data = cmd.data
        _require_initial_payment_status(data)
        idempotency_key = _normalize_idempotency_key(data.idempotency_key)

        # 幂等检查放在命令层（路由层不做）；重放装配与钩子共用 _idempotent_replay。
        replay = _idempotent_replay(db, cmd, idempotency_key)
        if replay is not None:
            return replay

        items,total_tax=validate_no_invoice_sale(cmd,db)

        order = OrderLifecycle.create_sale_order(
            db=db, account_id=cmd.account_id, operator=cmd.operator,
            items=items, sale_date=data.business_date,
            customer_id=data.customer_id,
            # 小规模纳税人 enable_vat=False，intake 不会按行税率推税；销项税按含税额拆分结果显式传入。
            tax_amount=total_tax,
            # 事实：这笔销售没有开发票，票号列保持为空，不伪造。
            has_invoice=False,
            notes=data.notes,
            payment_status=data.payment_status,
            allow_no_invoice=True,
            source_type=OrderSourceKind.NO_INVOICE,
            idempotency_key=idempotency_key,
            evidence=(data.evidence or "").strip() or None,
        )

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.SALE_ORDER,
            entity_id=order.id,
            summary=(f"无票销售单 {order.order_no} 已入账："
                     f"{len(items)} 行，含税合计 {order.total_price_l1}，"
                     f"其中销项税 {order.tax_amount_l1}"),
            ai_hint=("无票销售按实际成交含税金额价税分离：不含税收入进主营业务收入、"
                     "销项税按身份进应交增值税；不生成发票，申报时该笔销售额需按未开票收入申报。"),
            data=_order_payload(db, order, replay=False),
            changes={"total_price": f"+{order.total_price_l1}"}, success=True).to_dict()


def audit_rejected_no_invoice_sale(db: Any, account_id: int, operator: str,
                                   data: NoInvoiceSaleCreate,
                                   error: BusinessError) -> None:
    """拒绝也要留痕：业务事务已回滚，拒绝记录单独提交，写不进去不顶替原始错误。"""
    try:
        log_op(
            db, account_id, "failed", EntityType.SALE_ORDER.value, 0,
            f"无票销售被拒绝：{error.code.value}；{error.message}；"
            f"幂等键 {data.idempotency_key}，客户 #{data.customer_id}，{len(data.items)} 行",
            operator=operator,
        )
        commit_audit_side_record(db)
    except Exception:  # noqa: BLE001 - 审计失败不得掩盖业务错误
        db.rollback()
        logger.exception("无票销售拒绝审计写入失败")

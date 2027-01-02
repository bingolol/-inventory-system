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
from services.no_invoice_sales import (
    _normalize_idempotency_key, _require_initial_payment_status, validate_no_invoice_sale,
)
from services.no_invoice_identity import _request_fingerprint

import logging

from utils.dataclass_compat import dataclass
from typing import Any

import models
from commands import idempotency
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl,ValidationCheck
from crud.base import log_op
from enums import OrderSourceKind
from errors import BusinessError, ErrorCode
from uow import commit_audit_side_record
from lineage import reads
from operation_result import EntityType, OperationResult, OperationType
from services.order_receipt_projection import sale_receipt_payload
from services.no_invoice_receipt_status import (
    original_request_history,
)
from schemas.order import NoInvoiceSaleCreate

from ._lifecycle import OrderLifecycle
from ._impact import NO_INVOICE_SALE_IMPACT


logger = logging.getLogger("inventory")

_REQUEST_HISTORY = "record_request"
_REQUEST_SOURCE = "no_invoice_sale_request_v1"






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






def _find_existing(db: Any, account_id: int, idempotency_key: str):
    """按 (账本, 幂等键) 查已落库的无票销售单；未命中返回 None。"""
    return idempotency.find_by_key(db, models.SaleOrder, account_id, idempotency_key)
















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
        data=sale_receipt_payload(db, existing, replay=True),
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
            data=sale_receipt_payload(db, order, replay=False),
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

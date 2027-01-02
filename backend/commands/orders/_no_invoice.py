"""无票采购命令 — 无发票采购的正式入口（#314）

无票采购（个体户/小规模常见场景）按**实际成交金额**计入存货成本：
- 不生成 Invoice，不伪造 0 税率进项票，不产生 222102 进项税额；
- 借存货科目（materials→1403 / resale→1405），贷应付账款 2202 或
  其他应付款 2241（按 payment_method 的结算事实，复用采购凭证引擎）；
- 幂等键在命令层校验：同键重复提交返回原采购单，不新增订单/库存/凭证。

OrderIntake 的「必须由发票驱动」防线不动：本命令显式传 allow_no_invoice=True，
与发票路径互斥；直接 CreateOrder / POST /api/purchases 仍被拒。
"""
from services.no_invoice_purchases import (
    _normalize_idempotency_key, _require_separate_company_payment, validate_no_invoice_purchase,
)

import hashlib
import json
import logging
from utils.dataclass_compat import dataclass
from typing import Any

import models
from commands import idempotency
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl,ValidationCheck
from crud.base import log_op
from enums import OrderSourceKind, PaymentMethod, PaymentStatus
from errors import BusinessError, ErrorCode
from uow import commit_audit_side_record
from lineage import reads
from operation_result import EntityType, OperationResult, OperationType
from schemas.order import NoInvoicePurchaseCreate
from services.order_receipt_projection import purchase_receipt_payload
from services.no_invoice_receipt_status import (
    REQUEST_KINDS, REQUEST_OPERATION, original_request_history,
)

from ._lifecycle import OrderLifecycle
from ._impact import NO_INVOICE_PURCHASE_IMPACT


logger = logging.getLogger("inventory")

# 无票采购没有票面税率可依：行税率、行税额按 0 记录，入库成本取实际成交金额。
# 这里的 0 是「无票事实下的税额为零」，不是用空值顶替票面税额。




def _find_existing(db: Any, account_id: int, idempotency_key: str):
    """按 (账本, 幂等键) 查已落库的无票采购单；未命中返回 None。"""
    return idempotency.find_by_key(db, models.PurchaseOrder, account_id, idempotency_key)






def _purchase_fingerprint(data: NoInvoicePurchaseCreate) -> str:
    facts = {
        "supplier_id": data.supplier_id, "business_date": data.business_date.isoformat(),
        "payment_status": data.payment_status, "payment_method": data.payment_method,
        "purpose": data.purpose, "notes": data.notes,
        "evidence": (data.evidence or "").strip() or None,
        "items": sorted((row.product_id, row.quantity, format(row.unit_price.normalize(), "f"))
                        for row in data.items),
    }
    if data.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        facts["advancer_name"]=(data.advancer_name or "").strip() or None
        facts["advance_date"]=data.advance_date.isoformat() if data.advance_date else None
    return hashlib.sha256(json.dumps(facts, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _record_original_request(cmd, _db, result):
    if result["data"]["idempotent_replay"]:
        return ()
    kind = EntityType.PURCHASE_ORDER.value
    return (AuditRecord(
        operation=REQUEST_OPERATION, entity_type=kind, entity_id=result["entity_id"],
        detail="记录无票采购原请求摘要及成功回执",
        business_source={"model": kind, "kind": REQUEST_KINDS[kind],
                         "fingerprint": _purchase_fingerprint(cmd.data),
                         "original_receipt": result["data"]["original_receipt"]},
    ),)








@dataclass(kw_only=True)
class CreateNoInvoicePurchase(Command):
    business_date_field = "data.business_date"
    period_closed_action = "新增采购"
    data: NoInvoicePurchaseCreate = None

    contract = CommandContract(
        validation=(ValidationCheck("真实供应商、商品、用途、日期和实际个人垫付事实",validate_no_invoice_purchase),),
        idempotency=IdempotencyDecl(
            key="data.idempotency_key",
            source="无票采购输入契约的 idempotency_key（必填）：同账本同键命中已有"
                   "采购单即重放，不重复入库与过账"),
        audit=_record_original_request,
        replay_audit=lambda cmd, db, result: _audit_replay(cmd, db, result),
        impact=NO_INVOICE_PURCHASE_IMPACT,
    )

    def preview_existing(self, db: Any):
        """与正式重放同一份核对；预演只取回原记录，不写重放日志。"""
        key = _normalize_idempotency_key(self.data.idempotency_key)
        order = _matching_order(db, self, key)
        if order is not None:
            return purchase_receipt_payload(db, order, replay=True)
        _require_separate_company_payment(self.data)
        return None

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：同键重试返回首次采购单（装配与 handler 共用）。"""
        if self.data is None:
            return None
        key = idempotency.normalize_key(self.data.idempotency_key)
        if not key:
            return None
        return _idempotent_replay(db, self, key)


def _matching_order(db: Any, cmd, key: str):
    """比对不可变首次事实；旧记录缺摘要或内容不同时只拒绝重发，不猜。"""
    data = cmd.data
    # 幂等钩子早于普通命令校验，不可把矛盾输入与旧公司应付视为同一事实。
    data.require_no_company_advance_facts()
    order = _find_existing(db, cmd.account_id, key)
    if order is None:
        return None
    history = original_request_history(db, cmd.account_id, EntityType.PURCHASE_ORDER.value, order.id)
    if history is not None:
        if (order.source_type == OrderSourceKind.NO_INVOICE
                and history.get("fingerprint") == _purchase_fingerprint(data)):
            return order
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={
            "purchase_order_id": order.id,
            "details": "同一幂等键的原采购事实不同或无法核对；本次未新增，请核对原单"},
                            ai_instruction="STOP_RETRYING. 用 get_purchase_order 核对原单；改口不是另一单，不要换键重录。")
    # 没有首次原请求摘要的旧单，不用现已可变的事实倒推出旧请求，不授权重发。
    raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={
        "purchase_order_id": order.id,
        "details": "旧采购单缺原请求历史，不能证明为同一请求；请核对原单，不得另录"},
                        ai_instruction="STOP_RETRYING. 请核对明确的旧原单；不要为同一笔业务换键重录。")


def _audit_replay(cmd, db, result):
    return (AuditRecord(
        operation="create", entity_type=EntityType.PURCHASE_ORDER.value, entity_id=result["entity_id"],
        detail=(f"无票采购幂等命中（键 {idempotency.normalize_key(cmd.data.idempotency_key)}）：返回原单 "
                f"{result['data']['order_no']}，未新增订单/库存/凭证"),
    ),)


def _idempotent_replay(db: Any, cmd, idempotency_key: str):
    """幂等命中装配：钩子与 handler 回退共用同一份实现，不新增任何记录。"""
    existing = _matching_order(db, cmd, idempotency_key)
    if existing is None:
        return None
    return OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.PURCHASE_ORDER,
        entity_id=existing.id,
        summary=f"无票采购单 {existing.order_no} 已存在（幂等键命中），沿用首次结果",
        ai_hint=("检测到相同 idempotency_key 的无票采购单；本次为重复提交，"
                 "原成功回执与当前原单状态分别展示，缺证先核对；未新增订单、库存或凭证。"),
        data=purchase_receipt_payload(db, existing, replay=True),
        changes={"idempotent_replay": True}, success=True).to_dict()


@register(CreateNoInvoicePurchase)
class CreateNoInvoicePurchaseHandler(CommandHandler):
    @reads(models.Product.track_inventory_l3)
    def handle(self, cmd: CreateNoInvoicePurchase, db: Any) -> dict:
        data = cmd.data
        idempotency_key = _normalize_idempotency_key(data.idempotency_key)

        # 幂等检查放在命令层（路由层不做）；重放装配与钩子共用 _idempotent_replay。
        replay = _idempotent_replay(db, cmd, idempotency_key)
        if replay is not None:
            return replay
        inventory_account_code,items=validate_no_invoice_purchase(cmd,db)

        evidence = (data.evidence or "").strip() or None
        order = OrderLifecycle.create_purchase_order(
            db=db, account_id=cmd.account_id, operator=cmd.operator,
            items=items, purchase_date=data.business_date,
            supplier_id=data.supplier_id,
            notes=data.notes,
            payment_method=data.payment_method,
            payment_status=PaymentStatus.UNPAID,
            inventory_account_code=inventory_account_code,
            # 无票：没有可抵扣的进项税凭证，抵扣状态是明确的事实 False，不是未知。
            input_tax_deducted=False,
            allow_no_invoice=True,
            source_type=OrderSourceKind.NO_INVOICE,
            evidence=evidence,
            idempotency_key=idempotency_key,
        )

        if data.payment_method==PaymentMethod.PRIVATE_ADVANCE:
            from commands.base import dispatch
            from commands.personal_advance_commands import CreatePersonalAdvance
            from schemas.personal_advance import PersonalAdvanceCreate
            dispatch(CreatePersonalAdvance(account_id=cmd.account_id,operator=cmd.operator,
                data=PersonalAdvanceCreate(purchase_order_id=order.id,advancer_name=data.advancer_name,
                    advance_date=data.advance_date,amount=order.total_price_l1,debit_account_code=order.inventory_account_code_l3,
                    description=f"无票实际采购 {order.order_no} 个人垫付")),db)
            db.flush()

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PURCHASE_ORDER,
            entity_id=order.id,
            summary=(f"无票采购单 {order.order_no} 已入账："
                     f"{len(items)} 行，合计 {order.total_price_l1}"),
            ai_hint=("无票采购按实际成交金额计入存货成本，不生成发票、不产生进项税；"
                     "成本凭证为 借存货科目 / 贷应付账款或个人垫付。"),
            data=purchase_receipt_payload(db, order, replay=False),
            changes={"total_price": f"+{order.total_price_l1}"}, success=True).to_dict()


def audit_rejected_no_invoice(db: Any, account_id: int, operator: str,
                              data: NoInvoicePurchaseCreate,
                              error: BusinessError) -> None:
    """拒绝也要留痕：业务事务已回滚，拒绝记录单独提交，写不进去不顶替原始错误。"""
    try:
        log_op(
            db, account_id, "failed", EntityType.PURCHASE_ORDER.value, 0,
            f"无票采购被拒绝：{error.code.value}；{error.message}；"
            f"幂等键 {data.idempotency_key}，供应商 #{data.supplier_id}，{len(data.items)} 行",
            operator=operator,
        )
        commit_audit_side_record(db)
    except Exception:  # noqa: BLE001 - 审计失败不得掩盖业务错误
        db.rollback()
        logger.exception("无票采购拒绝审计写入失败")

"""无票采购命令 — 无发票采购的正式入口（#314）

无票采购（个体户/小规模常见场景）按**实际成交金额**计入存货成本：
- 不生成 Invoice，不伪造 0 税率进项票，不产生 222102 进项税额；
- 借存货科目（materials→1403 / resale→1405），贷应付账款 2202 或
  其他应付款 2241（按 payment_method 的结算事实，复用采购凭证引擎）；
- 幂等键在命令层校验：同键重复提交返回原采购单，不新增订单/库存/凭证。

OrderIntake 的「必须由发票驱动」防线不动：本命令显式传 allow_no_invoice=True，
与发票路径互斥；直接 CreateOrder / POST /api/purchases 仍被拒。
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
from domain.purchase_purpose import resolve_inventory_account_code
from enums import OrderSourceKind, PaymentMethod, PaymentStatus
from errors import BusinessError, ErrorCode
from uow import commit_audit_side_record
from lineage import reads
from operation_result import EntityType, OperationResult, OperationType
from schemas.order import NoInvoicePurchaseCreate
from services.no_invoice_receipt_status import (
    REQUEST_KINDS, REQUEST_OPERATION, current_order_state, make_original_receipt,
    original_request_history, read_original_receipt,
)
from utils.price import line_amount_from

from ._lifecycle import OrderLifecycle
from ._impact import NO_INVOICE_PURCHASE_IMPACT


logger = logging.getLogger("inventory")

# 无票采购没有票面税率可依：行税率、行税额按 0 记录，入库成本取实际成交金额。
# 这里的 0 是「无票事实下的税额为零」，不是用空值顶替票面税额。
NO_INVOICE_TAX_RATE = Decimal("0")
NO_INVOICE_TAX_AMOUNT = Decimal("0")


def _normalize_idempotency_key(raw: Optional[str]) -> str:
    """必填校验留在本域（文案按无票采购写）；空串归一化走幂等模块。"""
    key = idempotency.normalize_key(raw)
    if not key:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "无票采购必须提供 idempotency_key（幂等键），用于重试去重"},
            ai_instruction="STOP_RETRYING. 同一笔无票采购重试时必须沿用同一个 idempotency_key。",
        )
    return key


def _find_existing(db: Any, account_id: int, idempotency_key: str):
    """按 (账本, 幂等键) 查已落库的无票采购单；未命中返回 None。"""
    return idempotency.find_by_key(db, models.PurchaseOrder, account_id, idempotency_key)


def _require_supplier(db: Any, account_id: int, supplier_id: int):
    supplier = db.query(models.Supplier).filter(
        models.Supplier.id == supplier_id,
        models.Supplier.account_id == account_id,
    ).first()
    if supplier is None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"供应商不存在或不属于当前账本：supplier_id={supplier_id}"},
        )
    return supplier


def _build_items(db: Any, account_id: int, rows) -> List[dict]:
    """把录入行转成 intake 需要的事实：实际成交单价即成本，税率/税额为 0。"""
    items: List[dict] = []
    for row in rows:
        product = get_product(db, account_id, row.product_id)
        if product is None:
            raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND,
                                data={"product_id": row.product_id})
        if not product.track_inventory_l3:
            # 服务类商品没有数量账与移动加权成本；静默不写库存会让账面脱节，
            # 所以显式拒绝并点名正确入口。
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": (
                    f"无票采购只支持实物商品：{product.name} 是不追踪库存的服务类商品。"
                    "服务类支出请走费用入口或项目成本归集。"
                ), "product_id": row.product_id},
                ai_instruction="STOP_RETRYING. 该商品 track_inventory=False，禁止走无票采购入库。",
            )
        gross = line_amount_from(row.quantity, row.unit_price)
        items.append({
            "product_id": row.product_id,
            "quantity_l1": row.quantity,
            "unit_price_l1": row.unit_price,
            "tax_rate_l1": NO_INVOICE_TAX_RATE,
            "tax_amount_l1": NO_INVOICE_TAX_AMOUNT,
            "amount_with_tax_l1": gross,
        })
    return items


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


def _order_payload(db, order: models.PurchaseOrder, *, replay: bool) -> dict:
    kind = EntityType.PURCHASE_ORDER.value
    original = read_original_receipt(db, order, kind) if replay else make_original_receipt(order, kind)
    advance_state=None
    if order.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        rows=db.query(models.PersonalAdvance).filter_by(account_id=order.account_id,settled_entity_type=kind,settled_entity_id=order.id).all()
        if len(rows)!=1:
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"personal_advance","field_label":"原实际个人垫付明细（旧缺证待核）"})
        pa=rows[0];amount=pa.amount_l2 if pa.amount_l2 is not None else pa.amount_l1
        advance_state={"advance_id":pa.id,"advancer_name":pa.advancer_name,"advance_date":pa.advance_date_l1.date().isoformat(),
                         "amount":format(amount,"f"),"repayment_status":pa.repayment_status,"is_reversed":bool(pa.is_reversed)}
        if not replay:
            original["personal_advance"]={k:advance_state[k] for k in ("advance_id","advancer_name","advance_date","amount")}
        elif original is None or original.get(EntityType.PERSONAL_ADVANCE.value)!={k:advance_state[k] for k in ("advance_id","advancer_name","advance_date","amount")}:
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_personal_advance_receipt",
                "field_label":"原个人垫付首次成功回执，旧缺证仅待核不重录"})
    return {
        "purchase_id": order.id,
        "order_no": order.order_no,
        "source_type": order.source_type,
        "supplier_id": order.supplier_id,
        "inventory_account_code": order.inventory_account_code_l3,
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "total_price": order.total_price_l1,
        "tax_amount": order.tax_amount_l1,
        "idempotent_replay": replay,
        "original_receipt": original,
        "current": {**current_order_state(db, order, kind),"personal_advance":advance_state},
    }


def _require_separate_company_payment(data: NoInvoicePurchaseCreate) -> None:
    """新公司无票入库只立应付；付款事实必须由真实付款/核销入口处理。"""
    if data.payment_status == PaymentStatus.NEEDS_REVIEW:
        raise BusinessError(
            code=ErrorCode.ORDER_STATUS_MANUAL_FORBIDDEN,
            data={"details": "「待核」是退货金额无法核对时由系统派生的结算状态，不能手工指定。本次未登记。"},
            ai_instruction="STOP_RETRYING. 不要手工指定待核状态；无票采购只能先登记未支付。",
        )
    if data.payment_method == PaymentMethod.COMPANY and data.payment_status != PaymentStatus.UNPAID:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "新无票采购只能先登记入库和应付，不能直接标为已付或部分已付。本次未登记。"
                             "请先核对是否已有原采购单及付款。采购入库不能证明银行已付。"},
            ai_instruction=(
                "STOP_RETRYING. 先查 get_purchase_order、list_payments 和原银行流水。"
                "未入库且用户确认分开登记时，才以 unpaid 登记原采购事实；实际已付款、且尚无原付款或流水时，"
                "再按真实金额、日期和指定出款银行用 create_payment 关联原单。"
                "已有付款或流水先核对和正确归属，不重复记付款，不猜账户或用现金替代。"
            ),
        )


def validate_no_invoice_purchase(cmd,db):
    from policy.business_date import as_business_date,require_business_date_reached
    data=cmd.data
    _normalize_idempotency_key(data.idempotency_key)
    _require_separate_company_payment(data)
    _require_supplier(db,cmd.account_id,data.supplier_id)
    purpose=resolve_inventory_account_code(data.purpose)
    items=_build_items(db,cmd.account_id,data.items)
    OrderLifecycle._purchase_intake.validate_lines(db,cmd.account_id,items,purpose)
    if data.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        if not (data.advancer_name or "").strip() or data.advance_date is None or data.payment_status!=PaymentStatus.PAID:
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"实际个人全额垫付须明确垫付人、实际垫付日且供应商已付清；公司欠垫付人另由明细偿还，不猜姓名或日期"})
        if as_business_date(data.advance_date)<as_business_date(data.business_date):
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"实际垫付日不能早于采购日；预付款须走其正式事实"})
        require_business_date_reached(data.business_date);require_business_date_reached(data.advance_date)
    elif data.advancer_name is not None or data.advance_date is not None:
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"公司采购挂应付不能同时声明未关联的个人垫付事实"})
    return purpose,items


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
            return _order_payload(db, order, replay=True)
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
    order = _find_existing(db, cmd.account_id, key)
    if order is None:
        return None
    data = cmd.data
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
        data=_order_payload(db, existing, replay=True),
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
            data=_order_payload(db, order, replay=False),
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

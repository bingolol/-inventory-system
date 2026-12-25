"""无票采购命令 — 无发票采购的正式入口（#314）

无票采购（个体户/小规模常见场景）按**实际成交金额**计入存货成本：
- 不生成 Invoice，不伪造 0 税率进项票，不产生 222102 进项税额；
- 借存货科目（materials→1403 / resale→1405），贷应付账款 2202 或
  其他应付款 2241（按 payment_method 的结算事实，复用采购凭证引擎）；
- 幂等键在命令层校验：同键重复提交返回原采购单，不新增订单/库存/凭证。

OrderIntake 的「必须由发票驱动」防线不动：本命令显式传 allow_no_invoice=True，
与发票路径互斥；直接 CreateOrder / POST /api/purchases 仍被拒。
"""

import logging
from utils.dataclass_compat import dataclass
from decimal import Decimal
from typing import Any, List, Optional

import models
from commands import idempotency
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import CommandContract, IdempotencyDecl
from crud.base import log_op
from crud.products import get_product
from domain.purchase_purpose import resolve_inventory_account_code
from enums import OrderSourceKind, PaymentMethod, PaymentStatus
from errors import BusinessError, ErrorCode
from uow import commit_audit_side_record
from lineage import reads
from operation_result import EntityType, OperationResult, OperationType
from schemas.order import NoInvoicePurchaseCreate
from utils.price import line_amount_from

from ._lifecycle import OrderLifecycle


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


def _order_payload(order: models.PurchaseOrder, *, replay: bool) -> dict:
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
    }


def _require_separate_company_payment(data: NoInvoicePurchaseCreate) -> None:
    """新公司无票入库只立应付；付款事实必须由真实付款/核销入口处理。"""
    if data.payment_status == PaymentStatus.NEEDS_REVIEW:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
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


@dataclass(kw_only=True)
class CreateNoInvoicePurchase(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    data: NoInvoicePurchaseCreate = None

    contract = CommandContract(
        validation_waiver=(
            "无票采购校验（供应商存在、商品实物且在册、数量为正、用途与付款方式合法）"
            "在 handler 里依赖已加载的供应商与商品，且在写库前一次完成。"),
        idempotency=IdempotencyDecl(
            key="data.idempotency_key",
            source="无票采购输入契约的 idempotency_key（必填）：同账本同键命中已有"
                   "采购单即重放，不重复入库与过账"),
        audit_waiver=(
            "本批只立契约与幂等；采购单日志与幂等命中的留痕仍在 handler 与重放装配里。"),
    )

    def preview_existing(self, db: Any):
        """与正式重放同一份核对；预演只取回原记录，不写重放日志。"""
        key = _normalize_idempotency_key(self.data.idempotency_key)
        order = _matching_order(db, self, key)
        if order is not None:
            return _order_payload(order, replay=True)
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
    """只比对已保存的采购事实；现付款状态会随付款变化，不能当作原始状态。"""
    order = _find_existing(db, cmd.account_id, key)
    if order is None:
        return None
    data = cmd.data
    saved = sorted((line.product_id, line.quantity_l1, line.unit_price_l1) for line in order.items)
    requested = sorted((line.product_id, line.quantity, line.unit_price) for line in data.items)
    if (order.source_type != OrderSourceKind.NO_INVOICE
            or order.supplier_id != data.supplier_id
            or order.purchase_date_l1.date() != data.business_date
            or order.inventory_account_code_l3 != resolve_inventory_account_code(data.purpose)
            or order.payment_method != data.payment_method
            or (order.evidence or "").strip() != (data.evidence or "").strip()
            or (order.notes or "") != data.notes
            or saved != requested):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"purchase_order_id": order.id,
                  "details": f"与原采购单 #{order.id} 的记录不一致。本次未修改，也未新增。"
                             "请核对原采购单的业务事实和数量、单价。"},
            ai_instruction=(
                "STOP_RETRYING. 用 get_purchase_order 查看本账本原单，核对供应商、日期、用途、"
                "商品、数量及单价。改口不是另一单，不要换键重录，也不要说已更正。"
            ),
        )
    return order


def _idempotent_replay(db: Any, cmd, idempotency_key: str):
    """幂等命中装配：钩子与 handler 回退共用同一份实现，不新增任何记录。"""
    existing = _matching_order(db, cmd, idempotency_key)
    if existing is None:
        return None
    log_op(
        db, cmd.account_id, "create", EntityType.PURCHASE_ORDER.value, existing.id,
        f"无票采购幂等命中（键 {idempotency_key}）：返回原采购单 {existing.order_no}，"
        "未新增订单/库存/凭证",
        operator=cmd.operator,
    )
    return OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.PURCHASE_ORDER,
        entity_id=existing.id,
        summary=f"无票采购单 {existing.order_no} 已存在（幂等键命中），沿用首次结果",
        ai_hint=("检测到相同 idempotency_key 的无票采购单；本次为重复提交，"
                 "只回原单当前状态，不表示更正或付款成功；未新增订单、库存或凭证。"),
        data=_order_payload(existing, replay=True),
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
        _require_separate_company_payment(data)

        _require_supplier(db, cmd.account_id, data.supplier_id)
        # 用途是用户确认的业务事实：materials→1403 原材料，resale→1405 库存商品；
        # 不认识的用途由 resolve 直接拒绝，不默认按任何科目记账。
        inventory_account_code = resolve_inventory_account_code(data.purpose)
        items = _build_items(db, cmd.account_id, data.items)

        evidence = (data.evidence or "").strip() or None
        order = OrderLifecycle.create_purchase_order(
            db=db, account_id=cmd.account_id, operator=cmd.operator,
            items=items, purchase_date=data.business_date,
            supplier_id=data.supplier_id,
            notes=data.notes,
            payment_method=data.payment_method,
            payment_status=data.payment_status,
            inventory_account_code=inventory_account_code,
            # 无票：没有可抵扣的进项税凭证，抵扣状态是明确的事实 False，不是未知。
            input_tax_deducted=False,
            allow_no_invoice=True,
            source_type=OrderSourceKind.NO_INVOICE,
            evidence=evidence,
            idempotency_key=idempotency_key,
        )

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PURCHASE_ORDER,
            entity_id=order.id,
            summary=(f"无票采购单 {order.order_no} 已入账："
                     f"{len(items)} 行，合计 {order.total_price_l1}"),
            ai_hint=("无票采购按实际成交金额计入存货成本，不生成发票、不产生进项税；"
                     "成本凭证为 借存货科目 / 贷应付账款或个人垫付。"),
            data=_order_payload(order, replay=False),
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

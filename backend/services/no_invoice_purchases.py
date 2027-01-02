"""无票采购的事实校验与行金额准备；不创建订单。"""
from decimal import Decimal
from typing import Any, List, Optional

import models
from crud.products import get_product
from domain.idempotency_keys import normalize_key
from domain.purchase_purpose import resolve_inventory_account_code
from enums import PaymentMethod, PaymentStatus
from errors import BusinessError, ErrorCode
from schemas.order import NoInvoicePurchaseCreate
from services.order_intake import PURCHASE_INTAKE
from utils.price import line_amount_from


NO_INVOICE_TAX_RATE = Decimal("0")


NO_INVOICE_TAX_AMOUNT = Decimal("0")


def _normalize_idempotency_key(raw: Optional[str]) -> str:
    """必填校验留在本域（文案按无票采购写）；空串归一化走幂等模块。"""
    key = normalize_key(raw)
    if not key:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "无票采购必须提供 idempotency_key（幂等键），用于重试去重"},
            ai_instruction="STOP_RETRYING. 同一笔无票采购重试时必须沿用同一个 idempotency_key。",
        )
    return key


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
    data.require_no_company_advance_facts()
    _normalize_idempotency_key(data.idempotency_key)
    _require_separate_company_payment(data)
    _require_supplier(db,cmd.account_id,data.supplier_id)
    purpose=resolve_inventory_account_code(data.purpose)
    items=_build_items(db,cmd.account_id,data.items)
    PURCHASE_INTAKE.validate_lines(db,cmd.account_id,items,purpose)
    if data.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        if not (data.advancer_name or "").strip() or data.advance_date is None or data.payment_status!=PaymentStatus.PAID:
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"实际个人全额垫付须明确垫付人、实际垫付日且供应商已付清；公司欠垫付人另由明细偿还，不猜姓名或日期"})
        if as_business_date(data.advance_date)<as_business_date(data.business_date):
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"实际垫付日不能早于采购日；预付款须走其正式事实"})
        require_business_date_reached(data.business_date);require_business_date_reached(data.advance_date)
    return purpose,items

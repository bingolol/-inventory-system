"""无票销售的事实校验与行金额准备；不创建订单。"""
from decimal import Decimal
from typing import Any, List, Optional

import models
from crud.products import get_product
from domain.idempotency_keys import normalize_key
from enums import NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES, TaxpayerType
from errors import BusinessError, ErrorCode
from policy.taxpayer_context import context_for_date
from policy.vat_facts import resolve_small_scale_vat_policy
from schemas.order import NoInvoiceSaleCreate
from services.order_intake import SALE_INTAKE
from utils import Q2
from utils.price import MONEY_QUANT, ROUND_HALF_UP, line_amount_from, split_amounts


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
    key = normalize_key(raw)
    if not key:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "无票销售必须提供 idempotency_key（幂等键），用于重试去重"},
            ai_instruction="STOP_RETRYING. 同一笔无票销售重试时必须沿用同一个 idempotency_key。",
        )
    return key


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


def validate_no_invoice_sale(cmd,db):
    data=cmd.data
    _normalize_idempotency_key(data.idempotency_key)
    _require_initial_payment_status(data)
    _require_customer(db,cmd.account_id,data.customer_id)
    items,tax=prepare_sale_lines(db,cmd.account_id,data.business_date,data.items,data.tax_rate)
    SALE_INTAKE.validate_lines(db,cmd.account_id,items)
    return items,tax

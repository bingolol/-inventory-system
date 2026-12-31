"""发票录入入口——HTTP 普通建票、快捷建票、PDF 上传、收件执行共用的命令组装接缝。

路由只负责 payload → 本模块 → `CreateInvoice`/`CreateInvoiceWithFixedAsset` 的
一次性组装与响应装配；**校验顺序与内容归命令声明单**，路由不再自行判定，
也不再各自抄一份命令构造（三处平行组装会让同一个违规票从不同入口得到不同结果）。

`build_invoice_command` 是普通建票与上传共用的薄构造；`build_quick_invoice_command`
负责快捷入口的两条分叉（带固定资产块走 CreateInvoiceWithFixedAsset，否则走
CreateInvoice）。两者只做字段搬运与两处派生：

- `amount_without_tax = amount_with_tax - tax_amount`（BR-27：税额是外部输入，
  系统不推导；减法本身走 utils.price 的唯一实现）；
- 未声明认证结论时按方向/票种派生（进项专票待认证，其余不适用），这是
  GT-D06 的既有口径，不是缺值兜底。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from enums import CertificationStatus, PAYMENT_METHOD_VALUES
from errors import BusinessError, ErrorCode, legal_values_text
from schemas.invoice import InvoiceCreate, InvoiceQuickCreate
from utils.price import without_tax_from

from commands.orders import CreateInvoice, CreateInvoiceWithFixedAsset


def derive_certification(direction: str, invoice_type: str,
                         certification_status: Optional[str]) -> str:
    """认证结论：调用方给了就用；没给时进项专票按待认证，其余不适用。

    「没给」与「给了 n_a」是两件事：后者是调用方对「没有进项认证事项」的断言。
    """
    if certification_status:
        return certification_status
    if direction == "in" and invoice_type == "special":
        return CertificationStatus.PENDING
    return CertificationStatus.N_A


def build_invoice_command(payload: InvoiceCreate, *, account_id: int, operator: str,
                          items: Optional[list] = None,
                          pdf_path: Optional[str] = None) -> CreateInvoice:
    """普通建票也支持自动建单，保留调用方确认的用途及付款事实。"""
    if payload.sale_order_action == "auto_create" or payload.purchase_order_action == "auto_create":
        validate_invoice_order_entry(
            payload.business_date, payload.payment_method,
            require_payment_method=payload.direction == "in",
        )
    return CreateInvoice(
        account_id=account_id,
        operator=operator,
        invoice_no=payload.invoice_no,
        invoice_code=payload.invoice_code or "",
        direction=payload.direction,
        invoice_type=payload.invoice_type,
        tax_rate=payload.tax_rate,
        amount_without_tax=payload.amount_without_tax,
        tax_amount=payload.tax_amount,
        amount_with_tax=payload.amount_with_tax,
        counterparty_name=payload.counterparty_name,
        issue_date=payload.issue_date,
        business_date=payload.business_date,partner_id=payload.partner_id,
        pdf_path=pdf_path if pdf_path is not None else payload.pdf_path,
        image_url=payload.image_url or None,
        certification_status=derive_certification(
            payload.direction, payload.invoice_type, payload.certification_status),
        certification_date=payload.certification_date,
        related_order_id=payload.related_order_id,
        related_order_type=payload.related_order_type,
        sale_order_action=payload.sale_order_action,
        purchase_order_action=payload.purchase_order_action,
        related_original_invoice_id=payload.related_original_invoice_id,
        is_red_invoice=payload.is_red_invoice,
        change_type=payload.change_type,
        original_business_date=payload.original_business_date,
        change_date=payload.change_date,
        review_status=payload.review_status,
        review_reason=payload.review_reason,
        notes=payload.notes,
        items=items if items is not None else [],
        payment_method=payload.payment_method or "company",
        purpose=payload.purpose,
        advancer_name=payload.advancer_name,
        advance_date=payload.advance_date,
    )


def quick_invoice_amounts(payload: InvoiceQuickCreate) -> tuple[Decimal, Decimal]:
    """快捷入口的（税额, 不含税）：税额取外部输入，不含税走价税分离唯一实现。"""
    tax_amount = Decimal(str(payload.tax_amount))
    return tax_amount, without_tax_from(payload.amount_with_tax, tax_amount)


def build_quick_invoice_command(payload: InvoiceQuickCreate, *, account_id: int,
                                operator: str):
    """快捷建票的命令构造：带固定资产块时原子建票 + 建卡，否则普通建票。"""
    tax_amount, amount_without_tax = quick_invoice_amounts(payload)
    items = [it.model_dump() for it in payload.items]
    certification_status = derive_certification(
        payload.direction, payload.invoice_type, payload.certification_status)

    if payload.fixed_asset is not None:
        fa = payload.fixed_asset
        return CreateInvoiceWithFixedAsset(
            account_id=account_id,
            operator=operator,
            invoice_no=payload.invoice_no,
            invoice_code=payload.invoice_code or "",
            direction=payload.direction,
            invoice_type=payload.invoice_type,
            tax_rate=payload.tax_rate,
            amount_with_tax=payload.amount_with_tax,
            tax_amount=tax_amount,
            counterparty_name=payload.counterparty_name,
            seller_name=payload.seller_name,
            buyer_name=payload.buyer_name,
            issue_date=payload.issue_date,
            notes=payload.notes,
            items=items,
            purchase_order_action=payload.purchase_order_action,
            related_original_invoice_id=payload.related_original_invoice_id,
            is_red_invoice=payload.is_red_invoice,
            change_type=payload.change_type,
            original_business_date=payload.original_business_date,
            change_date=payload.change_date,
            review_status=payload.review_status,
            review_reason=payload.review_reason,
            asset_code=fa.asset_code,
            asset_name=fa.asset_name,
            category=fa.category,
            salvage_rate=fa.salvage_rate,
            useful_life=fa.useful_life,
            depreciation_method=fa.depreciation_method,
            start_date=fa.start_date,
            accumulated_depreciation=fa.accumulated_depreciation,
            asset_status=fa.asset_status,
            certification_status=certification_status,
            certification_date=payload.certification_date,
        )

    return CreateInvoice(
        account_id=account_id,
        operator=operator,
        invoice_no=payload.invoice_no,
        invoice_code=payload.invoice_code or "",
        direction=payload.direction,
        invoice_type=payload.invoice_type,
        tax_rate=payload.tax_rate,
        amount_without_tax=amount_without_tax,
        tax_amount=tax_amount,
        amount_with_tax=payload.amount_with_tax,
        counterparty_name=payload.counterparty_name,
        seller_name=payload.seller_name,
        buyer_name=payload.buyer_name,
        issue_date=payload.issue_date,
        pdf_path=payload.pdf_path,
        image_url=payload.image_url,
        notes=payload.notes,
        items=items,
        sale_order_action=payload.sale_order_action,
        purchase_order_action=payload.purchase_order_action,
        payment_method=payload.payment_method or "company",
        business_date=payload.business_date,partner_id=payload.partner_id,
        advancer_name=payload.advancer_name,
        advance_date=payload.advance_date,
        purpose=payload.purpose,
        related_order_id=payload.related_order_id,
        related_order_type=payload.related_order_type,
        related_original_invoice_id=payload.related_original_invoice_id,
        is_red_invoice=payload.is_red_invoice,
        change_type=payload.change_type,
        original_business_date=payload.original_business_date,
        change_date=payload.change_date,
        review_status=payload.review_status,
        review_reason=payload.review_reason,
        certification_status=certification_status,
        certification_date=payload.certification_date,
    )


_FIELD_LABELS = {
    "business_date": "业务日期",
    "payment_method": "付款方式",
}


def validate_invoice_order_entry(business_date: Any, payment_method: Any,
                                 *, require_payment_method: bool) -> None:
    """自动生成采购/销售单前，两个入口先校验同一组订单事实。"""
    for field, value in (("business_date", business_date), ("payment_method", payment_method)):
        if value is None or value == "":
            if field == "payment_method" and not require_payment_method:
                continue
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": field, "field_label": _FIELD_LABELS[field]},
            )
    if require_payment_method and payment_method not in PAYMENT_METHOD_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款方式不合法，合法值：{legal_values_text(PAYMENT_METHOD_VALUES)}，收到：{payment_method}",
                  "payment_method": payment_method,
                  "valid_values": list(PAYMENT_METHOD_VALUES)},
            ai_instruction="STOP_RETRYING. 付款方式决定贷方科目，不能猜；请确认是公司付款还是个人垫付。",
        )

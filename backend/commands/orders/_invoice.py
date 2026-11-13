"""发票 Command + Handler — 6 个命令覆盖发票全部业务操作

发票专有命令，不涉及销售/采购订单的创建/取消（那些在 _order.py）。
冲红级联逻辑在 _cascade.py。
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional, List

from sqlalchemy import or_

import models
from domain.line_tax import resolve_line_tax
from domain.purchase_purpose import resolve_inventory_account_code
from enums import (CertificationStatus, InvoiceChangeType, InvoiceDirection, InvoiceReviewStatus,
                   InvoiceType, OrderSourceKind, OrderStatus, PaymentMethod, TaxpayerType)
from utils import to_decimal, Q2
from utils.price import without_tax_from, line_amount_from, ROUND_HALF_UP
from errors import BusinessError, ErrorCode
from schemas.invoice import normalize_invoice_code, normalize_invoice_no, validate_private_advance_purchase
from services.personal_advance_link import create_linked_purchase_advance
from services.purchase_invoice_supplement import (
    post_supplement_adjustment, reject_second_supplement_error, supplement_voucher_invoice,
)
from services.payable_status import recalculate_payment_status
from services.asset_category import ensure_fixed_asset_category_change

from commands.base import Command, CommandHandler, register
from crud.base import log_op
from image_utils import delete_old_image
from accounting_engine import AccountingEngine
from lineage import reads, writes

from policy.entity_profile import build_profile
from policy.taxpayer_context import context_for_date
from policy.vat_facts import resolve_small_scale_vat_policy, validate_small_scale_invoice_rate
from crud.invoice_linkage import validate_link_target
from rules import enforce_rules
from services.accounting_periods import is_period_closed, period_label
from services.red_invoice import prepare_red_invoice, red_covers_original

from . import _cascade
from . import _invoice_orders
from operation_result import EntityType
from models import FixedAsset, Invoice, InvoiceItem, Product, TaxpayerTypeHistory

_engine = AccountingEngine()


def _find_invoice_conflict(db: Any, account_id: int, invoice_no: str,
                           invoice_code: str, exclude_id: Optional[int] = None):
    """按（代码+号码）或（无代码+号码）查同账本重复；不跨账本。"""
    query = db.query(models.Invoice).filter(models.Invoice.account_id == account_id)
    if invoice_code:
        query = query.filter(models.Invoice.invoice_code == invoice_code,
                             models.Invoice.invoice_no == invoice_no)
    else:
        query = query.filter(models.Invoice.invoice_no == invoice_no,
                             or_(models.Invoice.invoice_code.is_(None),
                                 models.Invoice.invoice_code == ""))
    if exclude_id is not None:
        query = query.filter(models.Invoice.id != exclude_id)
    return query.first()


def _raise_invoice_duplicate(existing, invoice_no: str, invoice_code: str) -> None:
    raise BusinessError(
        code=ErrorCode.INVOICE_DUPLICATE_NUMBER,
        data={"invoice_number": invoice_no, "invoice_code": invoice_code or "",
              "invoice_id": existing.id,
              "existing_id": existing.id,
              "existing_invoice_no": existing.invoice_no,
              "existing_invoice_code": existing.invoice_code or "",
              "counterparty_name": existing.counterparty_name},
    )



def _date_iso(value) -> str:
    if value is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "发票日期不可为空"})
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def _as_date(value) -> Optional[date]:
    """垫付/业务日期归一化为 date；无法解析时报错而不是猜测。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if hasattr(value, "year"):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"日期格式无效: {value}，应为 YYYY-MM-DD"})


def _q2(value) -> Decimal:
    """金额对齐到分：ROUND_HALF_UP，仓库统一口径。"""
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _reject_duplicate_no_invoice_purchase(db, cmd: "CreateInvoice", db_invoice: Invoice) -> None:
    """进项发票 auto_create 前的重复入库硬拦截（#316）。

    无票采购已按含税实付全额入存货成本；事后补开发票若仍选 auto_create，会另建一张
    同金额采购单，同一笔采购库存翻倍。四条全中才判定疑似同一笔：同账本、同供应商、
    同含税合计（Q2 对齐到分后相等）、同生效业务日期（business_date 回落
    issue_date_l1，与自动生单取同一个日期）。

    候选供应商取两条解析的并集（_invoice_candidate_supplier_ids）：counterparty_name ↔
    Supplier.name，加上 confirmed_business['partner_id'] 指定的供应商——自动生单在
    confirmed_business 存在时用 partner_id 当供应商，只按票面名称匹配会漏掉 partner 侧的
    无票采购单。候选集限定无票采购且未取消；不按「是否已关联发票」过滤——已关联过的
    也不允许再 auto_create 一张同金额新单。命中即拒绝并提示改用 link_existing 关联原单，
    不创建发票、不创建采购单。
    """
    effective_date = _as_date(cmd.business_date) or db_invoice.issue_date_l1
    candidate_supplier_ids = _invoice_candidate_supplier_ids(
        db, cmd.account_id, db_invoice.counterparty_name, cmd.confirmed_business)
    if not candidate_supplier_ids:
        return
    candidates = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.account_id == cmd.account_id,
        models.PurchaseOrder.supplier_id.in_(candidate_supplier_ids),
        models.PurchaseOrder.source_type == OrderSourceKind.NO_INVOICE,
        models.PurchaseOrder.status != OrderStatus.CANCELLED,
    ).all()
    invoice_total = _q2(db_invoice.amount_with_tax_l1)
    matched = [
        po for po in candidates
        if _q2(po.total_price_l1) == invoice_total
        and _as_date(po.purchase_date_l1) == effective_date
    ]
    if not matched:
        return
    raise BusinessError(
        code=ErrorCode.PURCHASE_ORDER_DUPLICATE_NO_INVOICE_MATCH,
        data={
            "supplier_name": db_invoice.counterparty_name,
            "amount_with_tax": invoice_total,
            "business_date": effective_date.strftime("%Y-%m-%d"),
            "matched_order_nos": "、".join(po.order_no or f"#{po.id}" for po in matched),
            "matched_order_ids": ",".join(str(po.id) for po in matched),
            "matched_purchase_orders": [
                {"id": po.id, "order_no": po.order_no} for po in matched
            ],
        },
    )


def _invoice_candidate_supplier_ids(db, account_id: int, counterparty_name,
                                    confirmed_business) -> set:
    """发票侧供应商的两条解析并集（#316 判据，与 _reject_duplicate_no_invoice_purchase 同口径）：
    counterparty_name ↔ Supplier.name，加 confirmed_business['partner_id'] 指定的供应商。"""
    ids = set()
    if counterparty_name:
        ids = {row[0] for row in db.query(models.Supplier.id).filter(
            models.Supplier.account_id == account_id,
            models.Supplier.name == counterparty_name,
        ).all()}
    partner_id = (confirmed_business or {}).get('partner_id')
    if partner_id is not None:
        partner = db.query(models.Supplier).filter(
            models.Supplier.account_id == account_id,
            models.Supplier.id == partner_id,
        ).first()
        if partner is not None:
            ids.add(partner.id)
    return ids


def _reject_supplier_mismatched_purchase_link(db, account_id: int, counterparty_name,
                                              confirmed_business, purchase_order) -> None:
    """link_existing 关联采购单前的供应商一致校验（#316 票面：校验同账本、供应商）。

    A 供应商的发票 link 到 B 供应商的无票采购，后续差额登记与补账（source 取
    purchase_order.supplier_id）都建立在错配关系上。判据对齐 P0-1 的名称∪partner_id
    并集：采购单没记供应商（supplier_id 为空）无从比对，放行；记了而发票侧解析不出
    同一供应商，422 拒绝。
    """
    if purchase_order is None or purchase_order.supplier_id is None:
        return
    candidate_supplier_ids = _invoice_candidate_supplier_ids(
        db, account_id, counterparty_name, confirmed_business)
    if purchase_order.supplier_id in candidate_supplier_ids:
        return
    supplier = db.query(models.Supplier).filter(
        models.Supplier.id == purchase_order.supplier_id,
        models.Supplier.account_id == account_id,
    ).first()
    raise BusinessError(
        code=ErrorCode.INVOICE_LINK_SUPPLIER_MISMATCH,
        data={
            "invoice_supplier": counterparty_name or "",
            "purchase_supplier": supplier.name if supplier else "",
            "order_no": purchase_order.order_no or f"#{purchase_order.id}",
            "order_id": purchase_order.id,
            "purchase_supplier_id": purchase_order.supplier_id,
        },
    )


def _reject_second_supplement_link(db, account_id: int, purchase_order,
                                   *, exclude_invoice_id) -> None:
    """link_existing 关联采购单前的单次补账校验（#316/F2）。

    补账按采购单维度幂等：该采购单已有任何一张发票的 purchase_invoice_supplement
    凭证时，再关联第二张补票，认证就会做第二笔独立差额调整、两次合计与票面对不上。
    取票面「拒绝」选项。该采购单一经补账（首张票认证），不再接受任何第二张补票的
    关联或认证。
    """
    if purchase_order is None:
        return
    supplemented = supplement_voucher_invoice(
        db, account_id, purchase_order.id, exclude_invoice_id=exclude_invoice_id)
    if supplemented is None:
        return
    raise reject_second_supplement_error(purchase_order, supplemented)


@writes(models.PurchaseInvoiceDiscrepancy.invoice_total_l1)
@writes(models.PurchaseInvoiceDiscrepancy.purchase_total_l1)
@writes(models.PurchaseInvoiceDiscrepancy.difference_l1)
def _register_purchase_invoice_discrepancy(db, account_id: int, invoice, purchase_order):
    """后补发票与采购单金额不一致时显式登记差额（#316）。

    link_existing 只建立关联不做账务；发票价税合计与采购单价税合计的差额
    若不落行就无任何记录。按 Q2 对齐到分后比较：相等不登记；同一
    （发票, 采购单）已有登记（pending 或 resolved）时幂等返回已有行，
    不重复出待办。差额 = 发票 − 采购，登记时固化快照，不随后续变化重算。
    """
    if purchase_order is None:
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            data={"order_type": "purchase_order", "order_id": invoice.related_order_id},
        )
    invoice_total = _q2(invoice.amount_with_tax_l1)
    purchase_total = _q2(purchase_order.total_price_l1)
    if invoice_total == purchase_total:
        return None
    existing = db.query(models.PurchaseInvoiceDiscrepancy).filter(
        models.PurchaseInvoiceDiscrepancy.account_id == account_id,
        models.PurchaseInvoiceDiscrepancy.invoice_id == invoice.id,
        models.PurchaseInvoiceDiscrepancy.purchase_order_id == purchase_order.id,
    ).first()
    if existing is not None:
        return existing
    row = models.PurchaseInvoiceDiscrepancy(
        account_id=account_id,
        invoice_id=invoice.id,
        purchase_order_id=purchase_order.id,
        invoice_total_l1=invoice_total,
        purchase_total_l1=purchase_total,
        difference_l1=invoice_total - purchase_total,
        status="pending",
    )
    db.add(row)
    db.flush()
    log_op(db, account_id, "create", "purchase_invoice_discrepancy", row.id,
           f"后补发票差额登记: 发票 {invoice.invoice_no} 含税 {invoice_total} 元与"
           f"采购单 #{purchase_order.id}（{purchase_order.order_no}）含税 {purchase_total} 元"
           f"差 {row.difference_l1} 元，待人工处理")
    db.flush()
    return row


def _validate_small_scale_out_invoice_rate(db, account_id: int, *, direction,
                                           invoice_type, is_red_invoice: bool,
                                           ref_date: date, rates, invoice_no) -> None:
    """小规模纳税人销项专用发票税率前置校验（缺陷 SS-D02，创建与 PATCH 共用）。

    小规模销项专票只允许 1%/3%（3% 为放弃减税，政策事实见 policy.vat_facts）。
    全局合法税率集合 {1,3,6,9,13}% 没有身份/方向/票种维度，6% 专票能一路
    落账并生成销售单、凭证与出库，直到季度报表才 422，账套已被污染。
    这里在写库前按业务日期的身份段校验，与申报侧
    crud.finance.tax_declarations 共用同一个 validate_small_scale_invoice_rate。

    范围限定专票：普票的 3% 放开/放弃减税口径另有政策分支，不在本次缺陷内；
    红字发票按原票税率冲回，不在创建/更新侧拦。
    """
    if is_red_invoice or direction != InvoiceDirection.OUT:
        return
    if invoice_type != InvoiceType.SPECIAL:
        return
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    context = context_for_date(db, account, ref_date)
    if context.taxpayer_type == TaxpayerType.GENERAL:
        return
    policy = resolve_small_scale_vat_policy(ref_date)
    for rate in rates:
        if rate is None:
            continue
        validate_small_scale_invoice_rate(policy, invoice_type, to_decimal(rate), invoice_no)


# ═══════════════════════════════════════════════════════════
# 1. CreateInvoice — 创建发票
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class CreateInvoice(Command):
    invoice_no: str = ""
    invoice_code: str = ""
    direction: str = ""
    invoice_type: str = ""
    tax_rate: Any = None
    amount_without_tax: Any = None
    tax_amount: Any = None
    amount_with_tax: Any = None
    counterparty_name: str = ""
    seller_name: str = ""
    buyer_name: str = ""
    issue_date: Any = None
    business_date: Any = None
    pdf_path: Optional[str] = None
    image_url: Optional[str] = None
    certification_status: str
    certification_date: Any = None
    related_order_id: Optional[int] = None
    related_order_type: Optional[str] = None
    related_original_invoice_id: Optional[int] = None
    is_red_invoice: bool = False
    change_type: Optional[str] = None
    original_business_date: Any = None
    change_date: Any = None
    review_status: Optional[str] = None
    review_reason: Optional[str] = None
    notes: str = ""
    items: List[dict]
    sale_order_action: Optional[str] = None
    purchase_order_action: Optional[str] = None
    # 进项发票自动生成采购单的付款方式：company（公司采购，贷 2202）或 private_advance（个人垫付，贷 2241）
    payment_method: str
    # 个人垫付采购：实际采购日期/垫付人/垫付日期必须显式提供，不得默认为发票日期
    advancer_name: Optional[str] = None
    advance_date: Any = None
    # 进项发票自动生成采购单的用途：materials（材料，借 1403）或 resale（商品，借 1405）
    purpose: Optional[str] = None
    confirmed_business: Optional[dict] = None

    def __post_init__(self):
        # 红字发票的原票引用在构造时即为必填：is_red_invoice=True 而 related_original_invoice_id
        # 缺失的状态不可表示，不留给 handler 深处的运行时校验
        if self.is_red_invoice and not self.related_original_invoice_id:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "CreateInvoice.related_original_invoice_id",
                      "field_label": "红字发票原票ID"},
            )


@register(CreateInvoice)
class CreateInvoiceHandler(CommandHandler):
    @writes(Invoice.certification_status_l3)
    @writes(Invoice.certification_date_l3)
    @writes(Invoice.tax_rate_l1)
    @writes(Invoice.amount_without_tax_l1)
    @writes(Invoice.tax_amount_l1)
    @writes(Invoice.amount_with_tax_l1)
    @writes(Invoice.issue_date_l1)
    # 票面行明细：数量/单价/税率/金额是发票原文数字，行税额与行含税是
    # 行税额口径（#104 累计尾差）的真相源
    @writes(InvoiceItem.quantity_l1)
    @writes(InvoiceItem.unit_price_l1)
    @writes(InvoiceItem.tax_rate_l1)
    @writes(InvoiceItem.total_price_l1)
    @writes(InvoiceItem.tax_amount_l1)
    @writes(InvoiceItem.amount_with_tax_l1)
    def handle(self, cmd: CreateInvoice, db: Any) -> Any:
        invoice_no = normalize_invoice_no(cmd.invoice_no)
        invoice_code = normalize_invoice_code(cmd.invoice_code) or ""
        existing = _find_invoice_conflict(db, cmd.account_id, invoice_no, invoice_code)
        if existing:
            _raise_invoice_duplicate(existing, invoice_no, invoice_code)
        is_red = cmd.is_red_invoice
        if not is_red and cmd.related_original_invoice_id is not None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "蓝字发票不得携带 related_original_invoice_id；红字发票请设置 is_red_invoice=true"},
            )
        if not is_red:
            dup_pids = [pid for pid, cnt in Counter(it['product_id'] for it in cmd.items).items() if cnt > 1]
            if dup_pids:
                raise BusinessError(code=ErrorCode.ORDER_DUPLICATE_PRODUCT, data={"product_ids": dup_pids})
            if any(it['quantity'] <= 0 for it in cmd.items):
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "普通发票行数量必须大于 0"},
                )
        else:
            linked_ids = [it.get('original_invoice_item_id') for it in cmd.items]
            duplicated = [oid for oid, cnt in Counter(
                oid for oid in linked_ids if oid is not None).items() if cnt > 1]
            if duplicated:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": f"红字发票重复关联同一原票行: {duplicated}"},
                )
        validate_link_target(db, cmd.account_id, cmd.related_order_type, cmd.related_order_id)
        _engine.validate_invoice_amounts(
            amount_without_tax=cmd.amount_without_tax,
            tax_amount=cmd.tax_amount,
            amount_with_tax=cmd.amount_with_tax
        )
        red_prepared = None
        if not is_red:
            normalized_lines = _engine.validate_invoice_line_amounts(
                cmd.items,
                amount_without_tax=cmd.amount_without_tax,
                tax_amount=cmd.tax_amount,
                amount_with_tax=cmd.amount_with_tax,
                is_red_invoice=False,
            )
        else:
            original_invoice = db.query(models.Invoice).filter(
                models.Invoice.id == cmd.related_original_invoice_id,
                models.Invoice.account_id == cmd.account_id,
            ).first()
            if not original_invoice:
                raise BusinessError(
                    code=ErrorCode.INVOICE_NOT_FOUND,
                    data={"invoice_id": cmd.related_original_invoice_id},
                )
            if original_invoice.is_reversed:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": f"原发票 {original_invoice.invoice_no} 已冲红，不能再次生成红字发票"},
                )
            red_prepared = prepare_red_invoice(
                db,
                account_id=cmd.account_id,
                original_invoice=original_invoice,
                items=cmd.items,
                header_net=cmd.amount_without_tax,
                header_tax=cmd.tax_amount,
                header_gross=cmd.amount_with_tax,
                change_type=cmd.change_type,
                change_date=cmd.change_date,
                original_business_date=cmd.original_business_date,
                review_status=cmd.review_status,
                review_reason=cmd.review_reason,
                exclude_invoice_id=None,
            )
            normalized_lines = red_prepared['normalized_lines']
        issue_date = cmd.issue_date
        if isinstance(issue_date, str):
            try:
                issue_date = datetime.strptime(issue_date, "%Y-%m-%d").date()
            except ValueError:
                raise BusinessError(
                    code=ErrorCode.INVOICE_INVALID_DATE,
                    data={"date": issue_date}
                )

        # 个人垫付采购校验（命令层深度防御，schema 层已有同一校验）
        advance_date_value = _as_date(cmd.advance_date)
        validate_private_advance_purchase(
            payment_method=cmd.payment_method or "company", direction=cmd.direction,
            purchase_order_action=cmd.purchase_order_action,
            has_fixed_asset=False, is_red_invoice=cmd.is_red_invoice,
            business_date=_as_date(cmd.business_date), advance_date=advance_date_value,
            advancer_name=cmd.advancer_name,
        )
        # 采购用途：materials→1403、resale→1405；未填保持旧入口 1405，未知值明确拒绝
        if cmd.purpose not in (None, ""):
            resolve_inventory_account_code(cmd.purpose)

        # 小规模销项专票税率前置校验：身份 + 业务日期 + 方向 + 票种（缺陷 SS-D02），
        # 在写库前拦截，避免已生成销售单/凭证/出库后再由报表侧 422。
        rates = []
        if cmd.tax_rate is not None:
            rates.append(cmd.tax_rate)
        rates.extend(it.get('tax_rate') for it in cmd.items if it.get('tax_rate') is not None)
        _validate_small_scale_out_invoice_rate(
            db, cmd.account_id, direction=cmd.direction, invoice_type=cmd.invoice_type,
            is_red_invoice=cmd.is_red_invoice,
            ref_date=_as_date(cmd.business_date) or _as_date(issue_date),
            rates=rates, invoice_no=cmd.invoice_no)

        db_invoice = models.Invoice(
            account_id=cmd.account_id,
            invoice_no=invoice_no,
            invoice_code=invoice_code,
            direction=cmd.direction,
            invoice_type=cmd.invoice_type,
            tax_rate_l1=cmd.tax_rate,
            amount_without_tax_l1=cmd.amount_without_tax,
            tax_amount_l1=cmd.tax_amount,
            amount_with_tax_l1=cmd.amount_with_tax,
            counterparty_name=cmd.counterparty_name,
            seller_name=cmd.seller_name,
            buyer_name=cmd.buyer_name,
            issue_date_l1=issue_date,
            pdf_path=cmd.pdf_path,
            image_url=cmd.image_url,
            certification_status_l3=cmd.certification_status,
            certification_date_l3=cmd.certification_date,
            related_order_id=cmd.related_order_id,
            related_order_type=cmd.related_order_type,
            related_original_invoice_id=cmd.related_original_invoice_id,
            is_red_invoice=is_red,
            change_type_l1=('normal' if not is_red else red_prepared['change_type']),
            original_business_date_l1=(None if not is_red
                                       else red_prepared['original_business_date']),
            change_date_l1=(None if not is_red else red_prepared['change_date']),
            review_status_l1=('not_required' if not is_red
                              else red_prepared['review_status']),
            review_reason_l1=('' if not is_red else red_prepared['review_reason']),
            notes=cmd.notes,
        )
        db.add(db_invoice)
        db.flush()

        for index, it in enumerate(cmd.items):
            line_amounts = normalized_lines[index] if normalized_lines else {}
            is_red_line = bool(line_amounts)
            line_total = (line_amounts['line_net'] if is_red_line
                          else line_amount_from(it['quantity'], it['unit_price']))
            line_tax_value = (line_amounts.get('line_tax') if is_red_line
                              else it.get('tax_amount'))
            if line_tax_value is None and cmd.tax_amount is not None:
                # 整票有税额时行税额不留空：是否可沿用整票税额由 domain.line_tax 判定（口径11）
                line_tax_value = resolve_line_tax(
                    None,
                    line_count=len(cmd.items),
                    header_tax=cmd.tax_amount,
                    line_index=index + 1,
                )
            inv_item = models.InvoiceItem(
                invoice_id=db_invoice.id,
                product_id=it['product_id'],
                quantity_l1=it['quantity'],
                unit_price_l1=it['unit_price'],
                tax_rate_l1=it['tax_rate'],
                total_price_l1=line_total,
                tax_amount_l1=line_tax_value,
                amount_with_tax_l1=(line_amounts.get('line_gross') if is_red_line
                                    else it.get('amount_with_tax')),
                original_invoice_item_id=line_amounts.get(
                    'original_invoice_item_id', it.get('original_invoice_item_id')),
            )
            db.add(inv_item)
        db.flush()

        if cmd.direction == InvoiceDirection.OUT:
            if cmd.sale_order_action == "link_existing":
                if not cmd.related_order_id:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": "sale_order_action=link_existing 时必填 related_order_id"}
                    )
                db_invoice.related_order_type = EntityType.SALE_ORDER.value
                db_invoice.related_order_id = cmd.related_order_id
            elif cmd.sale_order_action == "auto_create":
                sale_order = _invoice_orders._auto_generate_sale_order(
                    db, cmd.account_id, cmd.operator, db_invoice, cmd.items,
                    business_date=cmd.business_date,
                    confirmed_business=cmd.confirmed_business,
                )
                db_invoice.related_order_type = EntityType.SALE_ORDER.value
                db_invoice.related_order_id = sale_order.id

        if cmd.direction == InvoiceDirection.IN:
            if cmd.purchase_order_action == "link_existing":
                if not cmd.related_order_id:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": "purchase_order_action=link_existing 时必填 related_order_id"}
                    )
                linked_purchase_order = db.query(models.PurchaseOrder).filter(
                    models.PurchaseOrder.id == cmd.related_order_id,
                    models.PurchaseOrder.account_id == cmd.account_id,
                ).first()
                # 关联前先过供应商一致与单次补账两道门（#316；round1 审查 F1/F2）：
                # 校验失败不落关联，差额登记与补账只建立在通过校验的关系上
                _reject_supplier_mismatched_purchase_link(
                    db, cmd.account_id, db_invoice.counterparty_name,
                    cmd.confirmed_business, linked_purchase_order)
                _reject_second_supplement_link(
                    db, cmd.account_id, linked_purchase_order,
                    exclude_invoice_id=db_invoice.id)
                db_invoice.related_order_type = EntityType.PURCHASE_ORDER.value
                db_invoice.related_order_id = cmd.related_order_id
                # 关联建立后核对金额：与采购单不一致的差额显式登记（#316），相等不登记
                _register_purchase_invoice_discrepancy(
                    db, cmd.account_id, db_invoice, linked_purchase_order)
                # GT-D07：补票已认证时立即做价税分离入账；未认证则等认证命令再入账
                if db_invoice.certification_status_l3 == CertificationStatus.CERTIFIED:
                    post_supplement_adjustment(db, cmd.account_id, db_invoice)
            elif cmd.purchase_order_action == "auto_create":
                _reject_duplicate_no_invoice_purchase(db, cmd, db_invoice)
                purchase_order = _invoice_orders._auto_generate_purchase_order(
                    db, cmd.account_id, cmd.operator, db_invoice, cmd.items,
                    payment_method=cmd.payment_method,
                    business_date=cmd.business_date,
                    confirmed_business=cmd.confirmed_business,
                    purpose=cmd.purpose,
                )
                db_invoice.related_order_type = EntityType.PURCHASE_ORDER.value
                db_invoice.related_order_id = purchase_order.id
                if cmd.payment_method == PaymentMethod.PRIVATE_ADVANCE:
                    if purchase_order.status == OrderStatus.SUSPENDED:
                        # #83：挂起单据没有采购凭证，垫付明细无法基于凭证生成；
                        # 明确拒绝而不是静默跳过或改日期，避免留下无凭证的垫付记录。
                        raise BusinessError(
                            code=ErrorCode.VALIDATION_ERROR,
                            data={"details": (
                                f"个人垫付采购的业务日期 {purchase_order.purchase_date_l1:%Y-%m-%d} 是未来日期，"
                                "单据会挂起且不生成采购凭证，垫付明细无法生成；"
                                "请按实际采购/垫付日期录入，不要预填未来日期"
                            ), "order_id": purchase_order.id},
                            ai_instruction="STOP_RETRYING. 未来日期的个人垫付采购不能录入，请改用实际发生日期。",
                        )
                    advance = create_linked_purchase_advance(
                        db, cmd.account_id, purchase_order,
                        advancer_name=cmd.advancer_name, advance_date=advance_date_value,
                        description=f"由发票 {db_invoice.invoice_no} 个人垫付采购生成",
                    )
                    log_op(db, cmd.account_id, "create", EntityType.PERSONAL_ADVANCE.value, advance.id,
                           f"发票 {db_invoice.invoice_no} 个人垫付采购生成垫付明细 {advance.advance_no}"
                           f"（垫付人 {advance.advancer_name}，垫付日期 {advance.advance_date_l1:%Y-%m-%d}）",
                           operator=cmd.operator)
                    recalculate_payment_status(
                        db, cmd.account_id, EntityType.PURCHASE_ORDER.value, purchase_order.id)

        db.flush()
        enforce_rules(db, ["AS-02"], {"invoice_id": db_invoice.id})
        log_detail = (
            f"创建发票: {db_invoice.invoice_no} ({db_invoice.direction}/{db_invoice.invoice_type})"
            if not is_red else
            f"创建红字发票: {db_invoice.invoice_no} (change_type={db_invoice.change_type_l1}, "
            f"review={db_invoice.review_status_l1}, 原票={cmd.related_original_invoice_id})"
        )
        log_op(db, cmd.account_id, "create", EntityType.INVOICE.value, db_invoice.id,
             log_detail, operator=cmd.operator)
        db.flush()
        return db_invoice


# ═══════════════════════════════════════════════════════════
# 2. UpdateInvoice — 更新发票
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateInvoice(Command):
    invoice_id: int = 0
    invoice_no: Optional[str] = None
    invoice_code: Optional[str] = None
    direction: Optional[str] = None
    invoice_type: Optional[str] = None
    tax_rate: Any = None
    tax_rate_provided: bool = False
    amount_without_tax: Any = None
    tax_amount: Any = None
    amount_with_tax: Any = None
    counterparty_name: Optional[str] = None
    issue_date: Any = None
    pdf_path: Optional[str] = None
    certification_status: Optional[str] = None
    certification_date: Any = None
    related_order_id: Optional[int] = None
    related_order_type: Optional[str] = None
    change_type: Optional[str] = None
    original_business_date: Any = None
    change_date: Any = None
    review_status: Optional[str] = None
    review_reason: Optional[str] = None
    notes: Optional[str] = None
    image_url: Optional[str] = None
    items: Optional[List[dict]] = None


def _invoice_is_red(invoice) -> bool:
    return invoice.is_red_invoice


def _require_invoice_line_edit_allowed(invoice):
    if invoice.is_reversed or invoice.booked_date_l1 is not None:
        raise BusinessError(
            code=ErrorCode.INVOICE_LINE_EDIT_LOCKED,
            data={"invoice_no": invoice.invoice_no},
        )
    if _invoice_is_red(invoice):
        if invoice.review_status_l1 == "pending" and invoice.related_original_invoice_id:
            return
        raise BusinessError(
            code=ErrorCode.INVOICE_LINE_EDIT_LOCKED,
            data={"invoice_no": invoice.invoice_no},
        )
    if invoice.related_order_id is not None or invoice.related_original_invoice_id is not None:
        raise BusinessError(
            code=ErrorCode.INVOICE_LINE_EDIT_LOCKED,
            data={"invoice_no": invoice.invoice_no},
        )


def _line_audit_text(rows):
    if not rows:
        return "空"
    return "；".join(
        f"商品{row['product_id']}:税额{row['tax_amount']},含税{row['amount_with_tax']}"
        for row in rows
    )


# 红字行替换：明细行六列按红冲准备结果整体重建
@writes(InvoiceItem.quantity_l1)
@writes(InvoiceItem.unit_price_l1)
@writes(InvoiceItem.tax_rate_l1)
@writes(InvoiceItem.total_price_l1)
@writes(InvoiceItem.tax_amount_l1)
@writes(InvoiceItem.amount_with_tax_l1)
def _replace_invoice_items(db, invoice, requested_items, normalized_lines):
    invoice.items.clear()
    db.flush()
    for source, normalized in zip(requested_items, normalized_lines):
        invoice.items.append(models.InvoiceItem(
            product_id=source['product_id'],
            quantity_l1=source['quantity'],
            unit_price_l1=source['unit_price'],
            tax_rate_l1=source['tax_rate'],
            total_price_l1=normalized['line_net'],
            tax_amount_l1=normalized['line_tax'],
            amount_with_tax_l1=normalized['line_gross'],
            original_invoice_item_id=source.get('original_invoice_item_id'),
        ))
    db.flush()


@register(UpdateInvoice)
class UpdateInvoiceHandler(CommandHandler):
    @writes(Invoice.certification_status_l3)
    @writes(Invoice.certification_date_l3)
    # 红冲/变更现场才写这两列：原单业务日期定跨期更正的凭证属期，
    # 变更发生日期定更正凭证属期
    @writes(Invoice.original_business_date_l1)
    @writes(Invoice.change_date_l1)
    def handle(self, cmd: UpdateInvoice, db: Any) -> Any:
        invoice = db.query(models.Invoice).filter(
            models.Invoice.id == cmd.invoice_id,
            models.Invoice.account_id == cmd.account_id,
        ).first()
        if not invoice:
            raise BusinessError(
                code=ErrorCode.INVOICE_NOT_FOUND,
                data={"invoice_id": cmd.invoice_id}
            )
        new_no = (normalize_invoice_no(cmd.invoice_no)
                  if cmd.invoice_no is not None else invoice.invoice_no)
        new_code = (normalize_invoice_code(cmd.invoice_code) or ""
                    if cmd.invoice_code is not None
                    else (invoice.invoice_code or ""))
        if (new_no != invoice.invoice_no
                or new_code != (invoice.invoice_code or "")):
            existing = _find_invoice_conflict(db, cmd.account_id, new_no, new_code,
                                              exclude_id=invoice.id)
            if existing:
                _raise_invoice_duplicate(existing, new_no, new_code)
            invoice.invoice_no = new_no
            invoice.invoice_code = new_code
        normalized_lines = None
        red_prepared = None
        before_lines = []
        if cmd.items is not None:
            _require_invoice_line_edit_allowed(invoice)
            header_net = (cmd.amount_without_tax
                          if cmd.amount_without_tax is not None
                          else invoice.amount_without_tax_l1)
            header_tax = (cmd.tax_amount
                          if cmd.tax_amount is not None
                          else invoice.tax_amount_l1)
            header_gross = (cmd.amount_with_tax
                            if cmd.amount_with_tax is not None
                            else invoice.amount_with_tax_l1)
            if not _invoice_is_red(invoice):
                dup_pids = [
                    pid for pid, cnt in Counter(it['product_id'] for it in cmd.items).items()
                    if cnt > 1
                ]
                if dup_pids:
                    raise BusinessError(
                        code=ErrorCode.ORDER_DUPLICATE_PRODUCT,
                        data={"product_ids": dup_pids},
                    )
                normalized_lines = _engine.validate_invoice_line_amounts(
                    cmd.items,
                    amount_without_tax=header_net,
                    tax_amount=header_tax,
                    amount_with_tax=header_gross,
                    is_red_invoice=False,
                )
            else:
                original_invoice = db.query(models.Invoice).filter(
                    models.Invoice.id == invoice.related_original_invoice_id,
                    models.Invoice.account_id == cmd.account_id,
                ).first()
                if not original_invoice:
                    raise BusinessError(
                        code=ErrorCode.INVOICE_NOT_FOUND,
                        data={"invoice_id": invoice.related_original_invoice_id},
                    )
                linked_ids = [it.get('original_invoice_item_id') for it in cmd.items]
                duplicated = [oid for oid, cnt in Counter(
                    oid for oid in linked_ids if oid is not None).items() if cnt > 1]
                if duplicated:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": f"红字发票重复关联同一原票行: {duplicated}"},
                    )
                red_prepared = prepare_red_invoice(
                    db,
                    account_id=cmd.account_id,
                    original_invoice=original_invoice,
                    items=cmd.items,
                    header_net=header_net,
                    header_tax=header_tax,
                    header_gross=header_gross,
                    change_type=cmd.change_type or invoice.change_type_l1,
                    change_date=cmd.change_date or invoice.change_date_l1,
                    original_business_date=(
                        cmd.original_business_date or invoice.original_business_date_l1),
                    review_status=cmd.review_status,
                    review_reason=cmd.review_reason,
                    exclude_invoice_id=invoice.id,
                )
                normalized_lines = red_prepared['normalized_lines']
                if not normalized_lines:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": "待核红票必须按原票行补录逐行明细后才能确认"},
                    )
            before_lines = [{
                'product_id': item.product_id,
                'tax_amount': item.tax_amount_l1 if item.tax_amount_l1 is not None else '-',
                'amount_with_tax': (item.amount_with_tax_l1
                                    if item.amount_with_tax_l1 is not None else '-'),
            } for item in invoice.items]

        # 更新关联单据时同样校验目标存在且属于本账本，不能只靠 schema 值域放行
        if cmd.related_order_type is not None or cmd.related_order_id is not None:
            target_type = (cmd.related_order_type if cmd.related_order_type is not None
                           else invoice.related_order_type)
            target_id = (cmd.related_order_id if cmd.related_order_id is not None
                         else invoice.related_order_id)
            if (target_type is None) != (target_id is None):
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "关联单据类型和 ID 必须同时提供；不能只更新其中一项"},
                )
            if target_type is not None and target_id is not None:
                validate_link_target(db, cmd.account_id, target_type, target_id)

        original_counterparty_name = invoice.counterparty_name
        original_related_order_id = invoice.related_order_id
        field_map = {
            'invoice_no': new_no,
            'invoice_code': new_code,
            'direction': cmd.direction,
            'invoice_type': cmd.invoice_type,
            'amount_without_tax_l1': cmd.amount_without_tax,
            'tax_amount_l1': cmd.tax_amount,
            'amount_with_tax_l1': cmd.amount_with_tax,
            'counterparty_name': cmd.counterparty_name,
            'issue_date_l1': cmd.issue_date,
            'pdf_path': cmd.pdf_path,
            'certification_status_l3': cmd.certification_status,
            'certification_date_l3': cmd.certification_date,
            'related_order_id': cmd.related_order_id,
            'related_order_type': cmd.related_order_type,
            'notes': cmd.notes,
            'image_url': cmd.image_url,
        }
        for k, v in field_map.items():
            if v is not None:
                setattr(invoice, k, v)
        # 关联变更落到采购单时核对金额：与采购单不一致的差额显式登记（#316），相等不登记。
        # 与创建路径同一组门（供应商一致、单次补账），更新路径不能成为绕过入口（F1/F2）。
        # 供应商一致只在名称或关联目标相对库内现值变化时重核：供应商主数据改名不改变
        # 发票侧名称，未动名称的 PUT 不重跑（否则改名后合法关联全被误拒）；只改名称
        # 不带关联参数的 PATCH 也撞这道门，错配关系不能经 PATCH 建立。
        supplier_recheck_needed = (
            invoice.counterparty_name != original_counterparty_name
            or (cmd.related_order_id is not None
                and cmd.related_order_id != original_related_order_id))
        if ((cmd.related_order_id is not None or supplier_recheck_needed)
                and invoice.related_order_type == EntityType.PURCHASE_ORDER.value
                and invoice.related_order_id is not None):
            linked_purchase_order = db.query(models.PurchaseOrder).filter(
                models.PurchaseOrder.id == invoice.related_order_id,
                models.PurchaseOrder.account_id == cmd.account_id,
            ).first()
            if supplier_recheck_needed:
                _reject_supplier_mismatched_purchase_link(
                    db, cmd.account_id, invoice.counterparty_name,
                    None, linked_purchase_order)
            if cmd.related_order_id is not None:
                _reject_second_supplement_link(
                    db, cmd.account_id, linked_purchase_order,
                    exclude_invoice_id=invoice.id)
                _register_purchase_invoice_discrepancy(
                    db, cmd.account_id, invoice, linked_purchase_order)
        # GT-D07：更新路径也可能把补票置为已认证或补建关联，统一在落库后补记价税分离
        if (invoice.certification_status_l3 == CertificationStatus.CERTIFIED
                and invoice.direction == InvoiceDirection.IN):
            post_supplement_adjustment(db, cmd.account_id, invoice)
        if cmd.tax_rate_provided:
            invoice.tax_rate_l1 = cmd.tax_rate
        # PATCH 同样能把小规模销项专票改成 6%：按更新后的有效方向/票种/日期再校验一次
        update_rates = [invoice.tax_rate_l1]
        if cmd.items is not None:
            update_rates.extend(it.get('tax_rate') for it in cmd.items
                                if it.get('tax_rate') is not None)
        _validate_small_scale_out_invoice_rate(
            db, cmd.account_id, direction=invoice.direction,
            invoice_type=invoice.invoice_type, is_red_invoice=invoice.is_red_invoice,
            ref_date=_as_date(invoice.issue_date_l1), rates=update_rates,
            invoice_no=invoice.invoice_no)
        if red_prepared is not None:
            invoice.change_type_l1 = red_prepared['change_type']
            invoice.original_business_date_l1 = red_prepared['original_business_date']
            invoice.change_date_l1 = red_prepared['change_date']
            invoice.review_status_l1 = red_prepared['review_status']
            invoice.review_reason_l1 = red_prepared['review_reason']
        if normalized_lines is not None:
            _replace_invoice_items(db, invoice, cmd.items, normalized_lines)
            enforce_rules(db, ["AS-02"], {"invoice_id": invoice.id})
            after_lines = [{
                'product_id': source['product_id'],
                'tax_amount': normalized['line_tax'],
                'amount_with_tax': normalized['line_gross'],
            } for source, normalized in zip(cmd.items, normalized_lines)]
            detail = (
                f"更新发票: {invoice.invoice_no}; "
                f"{'红字行确认' if red_prepared is not None else '行明细更正'} "
                f"{len(cmd.items)} 行；"
                f"原明细[{_line_audit_text(before_lines)}]；"
                f"新明细[{_line_audit_text(after_lines)}]"
            )
        elif not _invoice_is_red(invoice) and invoice.items and (
            cmd.amount_without_tax is not None
            or cmd.tax_amount is not None
            or cmd.amount_with_tax is not None
        ):
            _engine.validate_invoice_line_amounts(
                [{
                    'quantity': item.quantity_l1,
                    'unit_price': item.unit_price_l1,
                    'tax_amount': item.tax_amount_l1,
                    'amount_with_tax': item.amount_with_tax_l1,
                } for item in invoice.items],
                amount_without_tax=invoice.amount_without_tax_l1,
                tax_amount=invoice.tax_amount_l1,
                amount_with_tax=invoice.amount_with_tax_l1,
                is_red_invoice=invoice.is_red_invoice,
            )
            detail = f"更新发票: {invoice.invoice_no}"
        else:
            detail = f"更新发票: {invoice.invoice_no}"
        log_op(db, cmd.account_id, "update", EntityType.INVOICE.value, cmd.invoice_id,
             detail, operator=cmd.operator)
        db.flush()
        return invoice


# ═══════════════════════════════════════════════════════════
# 3. CertifyInvoice — 认证进项专票
# ═══════════════════════════════════════════════════════════

@dataclass
class CertifyInvoice(Command):
    invoice_id: int = 0
    certification_date: Any = None


@register(CertifyInvoice)
class CertifyInvoiceHandler(CommandHandler):
    @writes(Invoice.certification_status_l3)
    @writes(Invoice.certification_date_l3)
    def handle(self, cmd: CertifyInvoice, db: Any) -> Any:
        invoice = db.query(models.Invoice).filter(
            models.Invoice.id == cmd.invoice_id,
            models.Invoice.account_id == cmd.account_id,
        ).first()
        if not invoice:
            raise BusinessError(
                code=ErrorCode.INVOICE_NOT_FOUND,
                data={"invoice_id": cmd.invoice_id}
            )
        if invoice.direction != InvoiceDirection.IN:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "只有进项发票可以认证"},
                ai_instruction="STOP_RETRYING. 只有进项发票（direction=in）可以认证。请检查发票方向。"
            )
        if invoice.invoice_type != InvoiceType.SPECIAL:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "只有专票可以认证"},
                ai_instruction="STOP_RETRYING. 只有专用发票（invoice_type=special）可以认证。请检查发票类型。"
            )
        if cmd.certification_date is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "认证日期 certification_date 必须传入"},
                ai_instruction="STOP_RETRYING. 认证日期必须用户录入，禁止系统自动填充。"
            )
        issue_date = cmd.certification_date
        if isinstance(issue_date, str):
            try:
                issue_date = datetime.strptime(issue_date, "%Y-%m-%d").date()
            except ValueError:
                raise BusinessError(
                    code=ErrorCode.INVOICE_INVALID_DATE,
                    data={"date": cmd.certification_date}
                )
        invoice.certification_status_l3 = "certified"
        invoice.certification_date_l3 = issue_date
        log_op(db, cmd.account_id, "update", EntityType.INVOICE.value, cmd.invoice_id,
             f"认证发票: {invoice.invoice_no}", operator=cmd.operator)
        db.flush()
        # GT-D07：无票采购后补专票认证后补记价税分离，票账同步；幂等，重复认证不重复入账
        post_supplement_adjustment(db, cmd.account_id, invoice)
        db.flush()
        return invoice


# ═══════════════════════════════════════════════════════════
# 4. CreateInvoiceWithFixedAsset — 发票+固定资产联合创建
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class CreateInvoiceWithFixedAsset(Command):
    invoice_no: str = ""
    invoice_code: str = ""
    direction: str
    invoice_type: str
    tax_rate: Any = None
    amount_with_tax: Any = None
    tax_amount: Any = None
    counterparty_name: str = ""
    seller_name: str = ""
    buyer_name: str = ""
    issue_date: Any = None
    notes: str = ""
    items: List[dict]
    purchase_order_action: Optional[str] = None
    related_original_invoice_id: Optional[int] = None
    is_red_invoice: bool = False
    change_type: Optional[str] = None
    original_business_date: Any = None
    change_date: Any = None
    review_status: Optional[str] = None
    review_reason: Optional[str] = None
    asset_code: str = ""
    asset_name: str = ""
    category: Optional[str] = None
    salvage_rate: Any = None
    useful_life: int = 0
    depreciation_method: str
    start_date: str = ""
    accumulated_depreciation: Any = None
    asset_status: str
    confirmed_business: Optional[dict] = None
    pdf_path: Optional[str] = None
    # 进项认证结论：无收件确认事实时由调用方显式声明（API 入口必填），本命令不代答
    certification_status: Optional[str] = None
    certification_date: Any = None

    def __post_init__(self):
        # 红字发票的原票引用在构造时即为必填：与 CreateInvoice 同一契约
        if self.is_red_invoice and not self.related_original_invoice_id:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "CreateInvoiceWithFixedAsset.related_original_invoice_id",
                      "field_label": "红字发票原票ID"},
            )


@register(CreateInvoiceWithFixedAsset)
class CreateInvoiceWithFixedAssetHandler(CommandHandler):
    @writes(Invoice.certification_status_l3)
    @writes(Invoice.certification_date_l3)
    @writes(FixedAsset.salvage_rate_l3)
    @writes(FixedAsset.useful_life_l3)
    @writes(FixedAsset.depreciation_method_l3)
    @writes(Invoice.tax_rate_l1)
    @writes(Invoice.amount_without_tax_l1)
    @writes(Invoice.tax_amount_l1)
    @writes(Invoice.amount_with_tax_l1)
    @writes(Invoice.issue_date_l1)
    @writes(InvoiceItem.quantity_l1)
    @writes(InvoiceItem.unit_price_l1)
    @writes(InvoiceItem.tax_rate_l1)
    @writes(InvoiceItem.total_price_l1)
    @writes(InvoiceItem.tax_amount_l1)
    @writes(InvoiceItem.amount_with_tax_l1)
    # 资产建卡：原值按是否抵扣从票面价税拆出，启用日期定折旧起始期间
    @writes(FixedAsset.original_value_l1)
    @writes(FixedAsset.start_date_l1)
    def handle(self, cmd: CreateInvoiceWithFixedAsset, db: Any) -> Any:
        invoice_no = normalize_invoice_no(cmd.invoice_no)
        invoice_code = normalize_invoice_code(cmd.invoice_code) or ""
        existing = _find_invoice_conflict(db, cmd.account_id, invoice_no, invoice_code)
        if existing:
            _raise_invoice_duplicate(existing, invoice_no, invoice_code)
        if not cmd.is_red_invoice and cmd.related_original_invoice_id is not None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "蓝字发票不得携带 related_original_invoice_id；红字发票请设置 is_red_invoice=true"},
            )
        # BR-37：同一蓝票同商品多行在应用层先拒，顺序在票号唯一之后、金额/税率身份之前
        if not cmd.is_red_invoice:
            dup_pids = [pid for pid, cnt in Counter(it['product_id'] for it in cmd.items).items()
                        if cnt > 1]
            if dup_pids:
                raise BusinessError(
                    code=ErrorCode.ORDER_DUPLICATE_PRODUCT,
                    data={"product_ids": dup_pids},
                )
        # BR-27: tax_amount 为外部输入（发票上的实际税额），系统不推导
        amount_with_tax = to_decimal(cmd.amount_with_tax)
        tax_amount = to_decimal(cmd.tax_amount)
        amount_without_tax = (amount_with_tax - tax_amount).quantize(Q2, rounding=ROUND_HALF_UP)
        _engine.validate_invoice_amounts(
            amount_without_tax=amount_without_tax,
            tax_amount=tax_amount,
            amount_with_tax=amount_with_tax,
        )
        # 固定资产票面可能只有一行占位明细，原值以整票金额为准，不做行合计校验。
        issue_date = datetime.strptime(cmd.issue_date, "%Y-%m-%d").date()
        start_date = datetime.strptime(cmd.start_date, "%Y-%m-%d").date()
        # 红字发票与蓝票通道同一判据源：变更类型/复核结论由 services.red_invoice
        # 按原票与票面事实派生（固资原票属行级豁免族，服务内部按豁免口径处理），
        # 本路径不固写标签。
        red_prepared = None
        if cmd.is_red_invoice:
            original_invoice = db.query(models.Invoice).filter(
                models.Invoice.id == cmd.related_original_invoice_id,
                models.Invoice.account_id == cmd.account_id,
            ).first()
            if not original_invoice:
                raise BusinessError(
                    code=ErrorCode.INVOICE_NOT_FOUND,
                    data={"invoice_id": cmd.related_original_invoice_id},
                )
            red_prepared = prepare_red_invoice(
                db,
                account_id=cmd.account_id,
                original_invoice=original_invoice,
                items=cmd.items,
                header_net=amount_without_tax,
                header_tax=tax_amount,
                header_gross=amount_with_tax,
                change_type=cmd.change_type,
                change_date=cmd.change_date,
                original_business_date=cmd.original_business_date,
                review_status=cmd.review_status,
                review_reason=cmd.review_reason,
                exclude_invoice_id=None,
            )
        # 认证结论两种真话形态：收件确认事实带抵扣结论，按票种派生；
        # 无确认事实时由调用方显式声明（certification_status 必填），缺两者即报错，
        # 不静默落 n_a——n_a 是"没有进项认证事项"的断言，不是缺值占位。
        if cmd.confirmed_business is not None:
            deducted = cmd.confirmed_business['input_tax_deducted']
            certification = {
                'certification_status_l3': ('certified' if deducted else 'pending') if cmd.invoice_type == InvoiceType.SPECIAL else 'n_a',
                'certification_date_l3': datetime.fromisoformat(cmd.confirmed_business['input_tax_deduction_date']) if deducted else None,
            }
        elif cmd.certification_status is not None:
            certification = {
                'certification_status_l3': cmd.certification_status,
                'certification_date_l3': cmd.certification_date,
            }
        else:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "CreateInvoiceWithFixedAsset.certification_status",
                      "field_label": "进项认证状态"},
            )

        red_fields = ({} if not cmd.is_red_invoice else {
            'original_business_date_l1': red_prepared['original_business_date'],
            'change_date_l1': red_prepared['change_date'],
            'review_reason_l1': red_prepared['review_reason'],
        })
        db_invoice = models.Invoice(
            account_id=cmd.account_id,
            invoice_no=invoice_no,
            invoice_code=invoice_code,
            direction=cmd.direction,
            invoice_type=cmd.invoice_type,
            tax_rate_l1=to_decimal(cmd.tax_rate),
            amount_without_tax_l1=amount_without_tax,
            tax_amount_l1=tax_amount,
            amount_with_tax_l1=amount_with_tax,
            counterparty_name=cmd.counterparty_name,
            seller_name=cmd.seller_name,
            buyer_name=cmd.buyer_name,
            issue_date_l1=issue_date,
            notes=cmd.notes,
            related_order_type=EntityType.FIXED_ASSET.value,
            pdf_path=cmd.pdf_path,
            certification_status_l3=certification['certification_status_l3'],
            certification_date_l3=certification['certification_date_l3'],
            change_type_l1=(InvoiceChangeType.NORMAL if not cmd.is_red_invoice
                            else red_prepared['change_type']),
            review_status_l1=(InvoiceReviewStatus.NOT_REQUIRED if not cmd.is_red_invoice
                              else red_prepared['review_status']),
            related_original_invoice_id=cmd.related_original_invoice_id,
            is_red_invoice=cmd.is_red_invoice,
            **red_fields,
        )
        db.add(db_invoice)
        db.flush()

        for it in cmd.items:
            line_total = line_amount_from(it['quantity'], it['unit_price'])
            inv_item = models.InvoiceItem(
                invoice_id=db_invoice.id,
                product_id=it['product_id'],
                quantity_l1=it['quantity'],
                unit_price_l1=it['unit_price'],
                tax_rate_l1=it['tax_rate'],
                total_price_l1=line_total,
                tax_amount_l1=it.get('tax_amount'),
                amount_with_tax_l1=it.get('amount_with_tax'),
            )
            db.add(inv_item)

        from finance_integration import post_journal
        from engine_finance import FinanceEngine
        fe = FinanceEngine(db, cmd.account_id)
        business_date = (cmd.confirmed_business['actual_date']
                         if cmd.confirmed_business is not None else issue_date)
        acct_conf = fe._account_config(business_date)
        enable_vat_deduction = acct_conf["enable_vat_deduction"] and cmd.invoice_type == InvoiceType.SPECIAL
        if cmd.confirmed_business is not None:
            enable_vat_deduction = enable_vat_deduction and cmd.confirmed_business['input_tax_deducted']
        acct_conf["enable_vat_deduction"] = enable_vat_deduction
        asset_original_value = amount_with_tax if not enable_vat_deduction else amount_without_tax
        if cmd.confirmed_business is not None:
            business_amount = to_decimal(cmd.confirmed_business['amount_with_tax'])
            business_tax = to_decimal(cmd.confirmed_business['tax_amount'])
            asset_original_value = business_amount - business_tax if enable_vat_deduction else business_amount

        db_asset = models.FixedAsset(
            account_id=cmd.account_id,
            asset_code=cmd.asset_code,
            name=cmd.asset_name,
            category=cmd.category,
            original_value_l1=asset_original_value,
            salvage_rate_l3=to_decimal(cmd.salvage_rate),
            useful_life_l3=cmd.useful_life,
            depreciation_method_l3=cmd.depreciation_method,
            start_date_l1=start_date,
            accumulated_depreciation_l4=to_decimal(cmd.accumulated_depreciation) if cmd.accumulated_depreciation else Decimal('0'),
            status=cmd.asset_status,
        )
        db.add(db_asset)
        db.flush()

        db_invoice.related_order_id = db_asset.id
        db.flush()

        enforce_rules(db, ["AS-02"], {"invoice_id": db_invoice.id})

        supplier_id = None
        if cmd.counterparty_name:
            supplier = db.query(models.Supplier).filter(
                models.Supplier.account_id == cmd.account_id,
                models.Supplier.name == cmd.counterparty_name,
            ).first()
            if supplier:
                supplier_id = supplier.id

        asset_journal = {
            "original_value": asset_original_value,
            "tax_amount": (to_decimal(cmd.confirmed_business['tax_amount']) if cmd.confirmed_business else tax_amount) if enable_vat_deduction else Decimal("0"),
            "amount_with_tax": to_decimal(cmd.confirmed_business['amount_with_tax']) if cmd.confirmed_business else amount_with_tax,
            "asset_id": db_asset.id,
            "partner_id": supplier_id,
            "date": _date_iso(business_date),
            "source_model": EntityType.FIXED_ASSET_PURCHASE.value,
            "source_id": db_asset.id,
            "account_config": acct_conf,
            # 固定资产发票路径只接受公司采购：个人垫付已被 validate_private_advance_purchase
            # 在 has_fixed_asset=True 时拒绝，付款方式由这条业务规则唯一确定
            "payment_method": PaymentMethod.COMPANY,
        }
        if supplier_id is None:
            # 无供应商名称时按资产本身挂往来，付款结算沿同资产往来核销
            asset_journal["partner_id"] = db_asset.id
            asset_journal["partner_type"] = EntityType.FIXED_ASSET.value
        else:
            # 对手方名称命中供应商主数据，往来对象类型即供应商
            asset_journal["partner_type"] = EntityType.SUPPLIER.value
        post_journal(db, cmd.account_id, EntityType.FIXED_ASSET_PURCHASE.value, asset_journal)

        log_op(db, cmd.account_id, "create", EntityType.INVOICE.value, db_invoice.id,
             f"创建固定资产发票: {db_invoice.invoice_no}", operator=cmd.operator)
        log_op(db, cmd.account_id, "create", EntityType.FIXED_ASSET.value, db_asset.id,
             f"创建固定资产: {db_asset.name}", operator=cmd.operator)

        return {EntityType.INVOICE.value: db_invoice, "asset": db_asset}


# ═══════════════════════════════════════════════════════════
# 5. ReverseInvoice — 红字发票冲红
# ═══════════════════════════════════════════════════════════

@dataclass
class ReverseInvoice(Command):
    original_invoice_id: int = 0
    red_invoice_id: int = 0
    reason: str = ""


@register(ReverseInvoice)
class ReverseInvoiceHandler(CommandHandler):
    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    @reads(Product.track_inventory_l3)
    # 入账日期在冲红过账时固化，跨期更正的凭证属期由原单业务日期/变更日期决定
    @reads(Invoice.original_business_date_l1)
    @reads(Invoice.change_date_l1)
    @writes(Invoice.booked_date_l1)
    def handle(self, cmd: ReverseInvoice, db: Any) -> Any:
        invoice = db.query(models.Invoice).filter(
            models.Invoice.id == cmd.original_invoice_id,
            models.Invoice.account_id == cmd.account_id,
        ).first()
        if not invoice:
            raise BusinessError(
                code=ErrorCode.INVOICE_NOT_FOUND,
                data={"invoice_id": cmd.original_invoice_id}
            )
        if invoice.is_reversed:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"发票 {invoice.invoice_no} 已被冲红，不可重复操作"},
                ai_instruction="STOP_RETRYING. 该发票已冲红，无需再次冲红。"
            )

        red_invoice = db.query(models.Invoice).filter(
            models.Invoice.id == cmd.red_invoice_id,
            models.Invoice.account_id == cmd.account_id,
        ).first()
        if not red_invoice:
            raise BusinessError(
                code=ErrorCode.INVOICE_NOT_FOUND,
                data={"invoice_id": cmd.red_invoice_id}
            )
        if red_invoice.related_original_invoice_id != invoice.id:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "红字发票必须关联到正确的原发票"},
                ai_instruction="STOP_RETRYING. 红字发票的 related_original_invoice_id 必须与原发票一致。"
            )
        if red_invoice.direction != invoice.direction:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "红字发票方向必须与原发票一致"},
                ai_instruction="STOP_RETRYING. 红字发票的 direction 必须与原发票相同。"
            )

        # 校验红字发票金额为负（票面金额符号相反）
        if red_invoice.amount_with_tax_l1 >= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "红字发票价税合计必须为负数"},
                ai_instruction="STOP_RETRYING. 红字发票的 amount_with_tax 必须小于 0。"
            )
        if red_invoice.booked_date_l1 is not None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"红字发票 {red_invoice.invoice_no} 已入账，不可重复冲红"},
                ai_instruction="STOP_RETRYING. 同一红字发票只能入账一次。"
            )
        if red_invoice.review_status_l1 == "pending":
            raise BusinessError(
                code=ErrorCode.RED_INVOICE_REVIEW_REQUIRED,
                data={
                    "invoice_no": red_invoice.invoice_no,
                    "reason": red_invoice.review_reason_l1 or "待人工确认",
                },
            )

        change_type = red_invoice.change_type_l1
        if change_type in (None, "normal"):
            change_type = "correction"
        original_date = red_invoice.original_business_date_l1 or invoice.issue_date_l1
        if change_type == "correction":
            if is_period_closed(db, cmd.account_id, original_date):
                raise BusinessError(
                    code=ErrorCode.PERIOD_CLOSED,
                    data={
                        "period": period_label(original_date),
                        "action": "按原凭证日期冲红",
                    },
                )
            posting_date = original_date
        else:
            if red_invoice.change_date_l1 is None:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "实物退货/销售折让红票缺少实际发生日期"},
                )
            if is_period_closed(db, cmd.account_id, red_invoice.change_date_l1):
                raise BusinessError(
                    code=ErrorCode.PERIOD_CLOSED,
                    data={
                        "period": period_label(red_invoice.change_date_l1),
                        "action": "在已月结期间退货/折让",
                    },
                )
            posting_date = red_invoice.change_date_l1

        red_invoice.booked_date_l1 = posting_date
        enforce_rules(db, ["AS-06"], {"invoice_id": red_invoice.id})

        cascade_result = _cascade.resolve_reversal(
            db=db,
            account_id=cmd.account_id,
            operator=cmd.operator,
            invoice=invoice,
            red_invoice=red_invoice,
            reason=cmd.reason,
        )

        if red_covers_original(db, invoice):
            invoice.is_reversed = True
            invoice.reversed_at = datetime.now()
        else:
            invoice.is_reversed = False
            invoice.reversed_at = None

        log_op(db, cmd.account_id, "reverse", EntityType.INVOICE.value, invoice.id,
             f"红字发票冲减: {invoice.invoice_no} → {red_invoice.invoice_no} "
             f"({change_type}, 记账日 {posting_date}), 级联: {', '.join(cascade_result)}",
             operator=cmd.operator)
        db.flush()

        return {"original_invoice": invoice, "red_invoice": red_invoice,
                "cascade": cascade_result}


# ═══════════════════════════════════════════════════════════
# 6. UpdateAssetWithInvoice — 资产更新联动发票
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateAssetWithInvoice(Command):
    asset_id: int = 0
    original_value: Any = None
    tax_amount: Any = None
    name: Optional[str] = None
    category: Optional[str] = None
    salvage_rate: Any = None
    useful_life: Optional[int] = None
    depreciation_method: Optional[str] = None
    start_date: Optional[str] = None
    status: Optional[str] = None


@register(UpdateAssetWithInvoice)
class UpdateAssetWithInvoiceHandler(CommandHandler):
    @writes(FixedAsset.salvage_rate_l3)
    @writes(FixedAsset.useful_life_l3)
    @writes(FixedAsset.depreciation_method_l3)
    # 资产原值订正与启用日期变更：原值随抵扣口径重算并冲红重记采购凭证
    @writes(FixedAsset.original_value_l1)
    @writes(FixedAsset.start_date_l1)
    def handle(self, cmd: UpdateAssetWithInvoice, db: Any) -> Any:
        asset = db.query(models.FixedAsset).filter(
            models.FixedAsset.id == cmd.asset_id,
            models.FixedAsset.account_id == cmd.account_id,
        ).first()
        if not asset:
            raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND, data={"asset_id": cmd.asset_id})
        invoice = db.query(models.Invoice).filter(
            models.Invoice.related_order_id == cmd.asset_id,
            models.Invoice.related_order_type == EntityType.FIXED_ASSET.value,
            models.Invoice.account_id == cmd.account_id,
        ).first()

        if cmd.original_value is not None and invoice and cmd.tax_amount is None:
            raise BusinessError(code=ErrorCode.INVOICE_TAX_REQUIRED,
                                data={'field': 'tax_amount', 'asset_id': asset.id, 'invoice_id': invoice.id},
                                action_data={'fields': ['tax_amount']})

        if cmd.original_value is not None:
            original_value = to_decimal(cmd.original_value)
            if not invoice:
                asset.original_value_l1 = original_value
            if invoice:
                # 税额必须显式输入；旧复合接口仍按明确输入同步票面并冲红重记。
                amount_with_tax = original_value
                tax_amount = to_decimal(cmd.tax_amount)
                amount_without_tax = without_tax_from(amount_with_tax, tax_amount)
                old_tax_amount = to_decimal(invoice.tax_amount_l1)
                old_amount_with_tax = to_decimal(invoice.amount_with_tax_l1)
                _engine.validate_invoice_amounts(
                    amount_without_tax=amount_without_tax,
                    tax_amount=tax_amount,
                    amount_with_tax=amount_with_tax,
                )
                invoice.amount_without_tax_l1 = amount_without_tax
                invoice.tax_amount_l1 = tax_amount
                invoice.amount_with_tax_l1 = amount_with_tax
                from finance_integration import reverse_journal, post_journal
                from engine_finance import FinanceEngine
                fe = FinanceEngine(db, cmd.account_id)
                confirmed = db.query(models.IntakeBusiness).join(
                    models.InvoiceIntake, models.InvoiceIntake.id == models.IntakeBusiness.intake_id
                ).filter(models.InvoiceIntake.account_id == cmd.account_id,
                         models.InvoiceIntake.invoice_id == invoice.id,
                         models.IntakeBusiness.status == 'executed').first()
                business_date = (confirmed.facts['actual_date']
                                 if confirmed is not None else invoice.issue_date_l1)
                acct_conf = fe._account_config(business_date)
                enable_vat_deduction = acct_conf["enable_vat_deduction"] and invoice.invoice_type == InvoiceType.SPECIAL
                if confirmed is not None and confirmed.facts.get('input_tax_deducted') is not None:
                    enable_vat_deduction = enable_vat_deduction and confirmed.facts['input_tax_deducted']
                acct_conf["enable_vat_deduction"] = enable_vat_deduction
                new_asset_value = amount_with_tax if not enable_vat_deduction else amount_without_tax
                asset.original_value_l1 = new_asset_value
                if amount_with_tax != old_amount_with_tax or tax_amount != old_tax_amount:
                    from finance_integration import reverse_fixed_asset_purchase_journal
                    # 原凭证可能是直接路由（fixed_asset）来源，逐一尝试冲红
                    reverse_fixed_asset_purchase_journal(db, cmd.account_id, asset.id, force=True)
                    supplier_id = None
                    if invoice.counterparty_name:
                        supplier = db.query(models.Supplier).filter(
                            models.Supplier.account_id == cmd.account_id,
                            models.Supplier.name == invoice.counterparty_name,
                        ).first()
                        if supplier:
                            supplier_id = supplier.id
                    asset_journal = {
                        "original_value": new_asset_value,
                        "tax_amount": tax_amount if enable_vat_deduction else Decimal("0"),
                        "amount_with_tax": amount_with_tax,
                        "asset_id": asset.id,
                        "partner_id": supplier_id,
                        "date": _date_iso(business_date),
                        "source_model": EntityType.FIXED_ASSET_PURCHASE.value,
                        "source_id": asset.id,
                        "account_config": acct_conf,
                        # 同上：固定资产发票路径的付款方式由「个人垫付在此路径被拒」确定
                        "payment_method": PaymentMethod.COMPANY,
                    }
                    if supplier_id is None:
                        asset_journal["partner_id"] = asset.id
                        asset_journal["partner_type"] = EntityType.FIXED_ASSET.value
                    else:
                        asset_journal["partner_type"] = EntityType.SUPPLIER.value
                    post_journal(db, cmd.account_id, EntityType.FIXED_ASSET_PURCHASE.value, asset_journal, force=True)

        if cmd.name is not None:
            asset.name = cmd.name
        if cmd.category is not None:
            ensure_fixed_asset_category_change(stored_category=asset.category,
                                               incoming_category=cmd.category)
            asset.category = cmd.category
        if cmd.salvage_rate is not None:
            asset.salvage_rate_l3 = to_decimal(cmd.salvage_rate)
        if cmd.useful_life is not None:
            asset.useful_life_l3 = cmd.useful_life
        if cmd.depreciation_method is not None:
            asset.depreciation_method_l3 = cmd.depreciation_method
        if cmd.start_date is not None:
            asset.start_date_l1 = datetime.strptime(cmd.start_date, "%Y-%m-%d").date()
        if cmd.status is not None:
            asset.status = cmd.status

        db.flush()
        log_op(db, cmd.account_id, "update", EntityType.FIXED_ASSET.value, asset.id,
             f"更新资产: {asset.name}", operator=cmd.operator)
        if invoice:
            log_op(db, cmd.account_id, "update", EntityType.INVOICE.value, invoice.id,
                 f"联动更新发票: {invoice.invoice_no}", operator=cmd.operator)
        return {"asset": asset, EntityType.INVOICE.value: invoice}


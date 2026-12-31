"""发票 Command + Handler — 6 个命令覆盖发票全部业务操作

发票专有命令，不涉及销售/采购订单的创建/取消（那些在 _order.py）。
冲红级联逻辑在 _cascade.py。
"""

from collections import Counter
from utils.dataclass_compat import dataclass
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
from utils.price import quantize, line_amount_from, ROUND_HALF_UP
from errors import BusinessError, ErrorCode
from schemas.invoice import (normalize_invoice_code, normalize_invoice_no,
                             require_blue_invoice_order_action,
                             validate_private_advance_purchase)
from services.purchase_invoice_supplement import post_supplement_adjustment,prepare_supplement_adjustment
from posted_document_guards import can_edit_invoice

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, dispatch, register
from commands.contract import AuditRecord,CommandContract,IdempotencyDecl,ValidationCheck
from ._invoice_impact import CREATE_INVOICE_IMPACT,UPDATE_INVOICE_IMPACT,CERTIFY_INVOICE_IMPACT,validate_create_invoice,validate_update_invoice,validate_certify_invoice,certify_replay,invoice_update_dates,invoice_financial_intent
from ._supplement_impact import SUPPLEMENT_IMPACT,validate_supplement_child,supplement_day
from commands.impact_asset_invoice_update import ASSET_INVOICE_UPDATE_IMPACT, validate_asset_invoice_update
from commands.impact_asset_invoice_create import ASSET_INVOICE_CREATE_IMPACT
from ._reverse_invoice_impact import (REVERSE_INVOICE_IMPACT,POST_RED_ADJUSTMENT_IMPACT,validate_reverse_invoice,
    validate_red_adjustment,replay_reverse_invoice,_facts as reverse_invoice_facts,_line_facts as red_line_facts,_request as red_request_fingerprint)
from commands.confirmation import ConfirmationDecl
from commands.orders._invoice_lines import (
    reject_duplicate_original_lines, reject_duplicate_products,
)
from crud.base import log_op
from accounting_engine import AccountingEngine
from lineage import reads, writes

from policy.taxpayer_context import context_for_date
from policy.vat_facts import resolve_small_scale_vat_policy, validate_small_scale_invoice_rate
from crud.invoice_linkage import invoice_candidate_supplier_ids, validate_link_target
from rules import enforce_rules
from services.red_invoice import prepare_red_invoice, red_covers_original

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


def _create_invoice_gate_date(cmd: "CreateInvoice", db):
    """建票月结闸门按生效业务日期取；红票按原业务日/变更日，普通票回落开票日。"""
    if cmd.is_red_invoice:
        return None
    return _as_date(cmd.business_date) or _as_date(cmd.issue_date)


# 金额对齐到分的唯一出处是 utils.price.quantize（AP-7.2/§2.5）；本地只留调用别名。
_q2 = quantize


def _reject_duplicate_no_invoice_purchase(db, cmd: "CreateInvoice", db_invoice: Invoice) -> None:
    """进项发票 auto_create 前的重复入库硬拦截。

    无票采购已按含税实付全额入存货成本；事后补开发票若仍选 auto_create，会另建一张
    同金额采购单，同一笔采购库存翻倍。四条全中才判定疑似同一笔：同账本、同供应商、
    同含税合计（Q2 对齐到分后相等）、同生效业务日期（business_date 回落
    issue_date_l1，与自动生单取同一个日期）。

    候选供应商取两条解析的并集（invoice_candidate_supplier_ids，crud.invoice_linkage）：counterparty_name ↔
    Supplier.name，加上 confirmed_business['partner_id'] 指定的供应商——自动生单在
    confirmed_business 存在时用 partner_id 当供应商，只按票面名称匹配会漏掉 partner 侧的
    无票采购单。候选集限定无票采购且未取消；不按「是否已关联发票」过滤——已关联过的
    也不允许再 auto_create 一张同金额新单。命中即拒绝并提示改用 link_existing 关联原单，
    不创建发票、不创建采购单。
    """
    effective_date = _as_date(cmd.business_date) or db_invoice.issue_date_l1
    candidate_supplier_ids = invoice_candidate_supplier_ids(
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
    business_date_field = _create_invoice_gate_date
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
    partner_id: Optional[int] = None

    contract=CommandContract(impact=CREATE_INVOICE_IMPACT,
        validation=(ValidationCheck("正式票面唯一来源及实际业务事实",validate_create_invoice),),
        audit=lambda cmd,db,result:(AuditRecord(operation="create",entity_type=EntityType.INVOICE.value,entity_id=result.id,
            detail=(f"创建发票 {result.invoice_no} ({result.direction}/{result.invoice_type})" if not result.is_red_invoice else
                    f"登记红字发票 {result.invoice_no} 原票#{result.related_original_invoice_id}，复核 {result.review_status_l1}，未正式冲红")),))

    def __post_init__(self):
        # 红字发票的原票引用在构造时即为必填：is_red_invoice=True 而 related_original_invoice_id
        # 缺失的状态不可表示，不留给 handler 深处的运行时校验
        if self.is_red_invoice and not self.related_original_invoice_id:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "CreateInvoice.related_original_invoice_id",
                      "field_label": "红字发票原票ID"},
            )
        # 蓝字发票必须有订单去向。schema 已拦 API 入口，这里再拦一次
        # 内部 dispatch（资料收件、脚本、以后的批量导入），避免绕过 schema 造出无订单蓝票。
        # 与 schema 共用同一个实现，不另写一套口径。
        require_blue_invoice_order_action(
            direction=self.direction, is_red_invoice=self.is_red_invoice,
            sale_order_action=self.sale_order_action,
            purchase_order_action=self.purchase_order_action,
            related_order_id=self.related_order_id,
            related_order_type=self.related_order_type,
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
    # 行税额口径（累计尾差）的真相源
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
            reject_duplicate_products(cmd.items)
            if any(it['quantity'] <= 0 for it in cmd.items):
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "普通发票行数量必须大于 0"},
                )
        else:
            reject_duplicate_original_lines(cmd.items)
        target_type = cmd.related_order_type
        if not is_red:
            if cmd.direction == InvoiceDirection.OUT and cmd.sale_order_action == "link_existing":
                target_type = EntityType.SALE_ORDER.value
            elif cmd.direction == InvoiceDirection.IN and cmd.purchase_order_action == "link_existing":
                target_type = EntityType.PURCHASE_ORDER.value
            if cmd.related_order_type is not None and cmd.related_order_type != target_type:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": "关联单据类型与发票指定的建单动作不一致"})
        validate_link_target(db, cmd.account_id, target_type, cmd.related_order_id)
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
        # 红票记账日取自身开票日期，缺值即不可入账：不回退原票日期，
        # 由列的非空约束之外先给出业务错误，而不是让写库阶段抛完整性异常
        if is_red and cmd.issue_date is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "CreateInvoice.issue_date",
                      "field_label": "红字发票开票日期"},
            )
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
            related_original_invoice_id=cmd.related_original_invoice_id,
            is_red_invoice=is_red,
            change_type_l1=('normal' if not is_red else red_prepared['change_type']),
            original_business_date_l1=(None if not is_red
                                       else red_prepared['original_business_date']),
            change_date_l1=(None if not is_red else red_prepared['change_date']),
            review_status_l1=(InvoiceReviewStatus.PENDING if is_red
                              else InvoiceReviewStatus.NOT_REQUIRED),
            review_reason_l1=('' if not is_red else red_prepared['review_reason']),
            notes=cmd.notes,
        )
        db.add(db_invoice)
        db.flush()
        if db_invoice.pdf_path:
            from services.attachments import bind_invoice_original
            bind_invoice_original(db, cmd.account_id, db_invoice)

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

        # 全部明细落库后才写关联、确认红票，防止锁定后仍能增加明细。
        # 采购差额登记会刷新会话。关联目标通过校验后，类型和编号必须成对落库。
        if is_red or (cmd.purchase_order_action != "link_existing" and cmd.sale_order_action != "link_existing"):
            db_invoice.related_order_id = cmd.related_order_id
            db_invoice.related_order_type = cmd.related_order_type
        if is_red:
            # 红票冲回原单，复用开票表单也不能再生成正向业务。
            db_invoice.review_status_l1 = red_prepared['review_status']
        elif cmd.direction == InvoiceDirection.OUT:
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
                    confirmed_business=cmd.confirmed_business,partner_id=cmd.partner_id,
                )
                db_invoice.related_order_type = EntityType.SALE_ORDER.value
                db_invoice.related_order_id = sale_order.id

        elif cmd.direction == InvoiceDirection.IN:
            if cmd.purchase_order_action == "link_existing":
                if not cmd.related_order_id:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": "purchase_order_action=link_existing 时必填 related_order_id"}
                    )
                # 关联前先过供应商一致与单次补账两道门：
                # 三道门经 crud.invoice_linkage.validate_link_target 单一入口编排，
                # 与更新路径共用同一份触发条件与执行顺序，校验失败不落关联，
                # 差额登记与补账只建立在通过校验的关系上
                validate_link_target(
                    db, cmd.account_id, EntityType.PURCHASE_ORDER.value, cmd.related_order_id,
                    invoice=db_invoice, counterparty_name=db_invoice.counterparty_name,
                    confirmed_business=cmd.confirmed_business,
                    exclude_invoice_id=db_invoice.id,
                    supplier_recheck=True, purchase_gates=True,operator=cmd.operator)
                db_invoice.related_order_type = EntityType.PURCHASE_ORDER.value
                db_invoice.related_order_id = cmd.related_order_id
                # GT-D07：补票已认证时立即做价税分离入账；未认证则等认证命令再入账
                if db_invoice.certification_status_l3 == CertificationStatus.CERTIFIED:
                    _dispatch_supplement(db,cmd,db_invoice)
            elif cmd.purchase_order_action == "auto_create":
                _reject_duplicate_no_invoice_purchase(db, cmd, db_invoice)
                purchase_order = _invoice_orders._auto_generate_purchase_order(
                    db, cmd.account_id, cmd.operator, db_invoice, cmd.items,
                    payment_method=cmd.payment_method,
                    business_date=cmd.business_date,
                    confirmed_business=cmd.confirmed_business,
                    purpose=cmd.purpose,partner_id=cmd.partner_id,
                )
                db_invoice.related_order_type = EntityType.PURCHASE_ORDER.value
                db_invoice.related_order_id = purchase_order.id
                if cmd.payment_method == PaymentMethod.PRIVATE_ADVANCE:
                    if purchase_order.status == OrderStatus.SUSPENDED:
                        # 挂起单据没有采购凭证，垫付明细无法基于凭证生成；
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
                    from commands.personal_advance_commands import CreatePersonalAdvance
                    from schemas.personal_advance import PersonalAdvanceCreate
                    dispatch(CreatePersonalAdvance(account_id=cmd.account_id,operator=cmd.operator,
                        data=PersonalAdvanceCreate(purchase_order_id=purchase_order.id,advancer_name=cmd.advancer_name,
                            advance_date=advance_date_value,amount=purchase_order.total_price_l1,
                            debit_account_code=purchase_order.inventory_account_code_l3,
                            description=f"由发票 {db_invoice.invoice_no} 实际个人垫付采购生成")),db)


        db.flush()
        enforce_rules(db, ["AS-02"], {"invoice_id": db_invoice.id})
        db.flush()
        return db_invoice


# ═══════════════════════════════════════════════════════════
# 2. UpdateInvoice — 更新发票
# ═══════════════════════════════════════════════════════════

def _invoice_edit_date(cmd,db):
    return invoice_update_dates(cmd,db)


@dataclass
class UpdateInvoice(Command):
    contract=CommandContract(impact=UPDATE_INVOICE_IMPACT,validation=(ValidationCheck("同账原票、真实变更和属期",validate_update_invoice),),
        audit=lambda cmd,db,result:(AuditRecord(operation="update",entity_type=EntityType.INVOICE.value,entity_id=result.id,detail=cmd.audit_detail),))
    business_date_field = _invoice_edit_date
    period_closed_action = "修改发票"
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
            original_invoice_item_id=normalized.get('original_invoice_item_id',source.get('original_invoice_item_id')),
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
        if not can_edit_invoice(invoice):
            raise BusinessError(
                code=ErrorCode.INVOICE_LINE_EDIT_LOCKED,
                data={"invoice_no": invoice.invoice_no},
            )
        if invoice.issue_date_l1 is None:
            raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                                data={"field": "issue_date_l1", "field_label": "原发票日期"})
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
                reject_duplicate_products(cmd.items)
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

        # 关联目标和确认状态会锁定整票。先在当前事务内写完明细，再一次性封存。
        if normalized_lines is not None:
            _replace_invoice_items(db, invoice, cmd.items, normalized_lines)

        original_counterparty_name = invoice.counterparty_name
        original_related_order_id = invoice.related_order_id
        original_related_order_type = invoice.related_order_type
        original_pdf_path = invoice.pdf_path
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
        if cmd.pdf_path is not None:
            from services.attachments import bind_invoice_original
            bind_invoice_original(db, cmd.account_id, invoice, existing_ref=original_pdf_path)

        # 关联变更落到采购单时核对金额：与采购单不一致的差额显式登记，相等不登记。
        # 与创建路径同一组门（供应商一致、单次补账），都经 crud.invoice_linkage 的
        # validate_link_target 单一入口编排，更新路径不能成为绕过入口。
        # 供应商一致只在名称或关联目标相对库内现值变化时重核：关联目标是
        # related_order_type + related_order_id 成对，任一相对库内现值变化都算变化——
        # type 翻转（如 sale_order 翻成 purchase_order、id 沿用旧值撞号）同样必须重核，
        # type-only PUT 不能零门建立错配采购关联（round3 R3-1）。供应商主数据改名不改变
        # 发票侧名称，未动名称与关联的 PUT 不重跑（否则改名后合法关联全被误拒）；只改
        # 名称不带关联参数的 PATCH 也撞这道门，错配关系不能经 PATCH 建立。
        related_target_changed = (
            (cmd.related_order_type is not None
             and cmd.related_order_type != original_related_order_type)
            or (cmd.related_order_id is not None
                and cmd.related_order_id != original_related_order_id))
        supplier_recheck_needed = (
            invoice.counterparty_name != original_counterparty_name
            or related_target_changed)
        if ((cmd.related_order_id is not None or supplier_recheck_needed)
                and invoice.related_order_type == EntityType.PURCHASE_ORDER.value
                and invoice.related_order_id is not None):
            validate_link_target(
                db, cmd.account_id, invoice.related_order_type, invoice.related_order_id,
                invoice=invoice, counterparty_name=invoice.counterparty_name,
                exclude_invoice_id=invoice.id,
                supplier_recheck=supplier_recheck_needed,
                # type 翻转即新建采购关联：单次补账门与差额登记不能被 type-only PUT
                # 绕开（round4 发现1，A 档复现），与供应商一致门同跟关联目标变化。
                purchase_gates=(cmd.related_order_id is not None or related_target_changed),operator=cmd.operator)
        # GT-D07：更新路径也可能把补票置为已认证或补建关联，统一在落库后补记价税分离
        if (invoice_financial_intent(cmd) and invoice.certification_status_l3 == CertificationStatus.CERTIFIED
                and invoice.direction == InvoiceDirection.IN):
            _dispatch_supplement(db,cmd,invoice)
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
            invoice.review_reason_l1 = red_prepared['review_reason']
        if normalized_lines is not None:
            if red_prepared is not None:
                invoice.review_status_l1 = red_prepared['review_status']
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
        cmd.audit_detail=detail
        db.flush()
        return invoice


# ═══════════════════════════════════════════════════════════
# 3. CertifyInvoice — 认证进项专票
# ═══════════════════════════════════════════════════════════

@dataclass
class CertifyInvoice(Command):
    contract=CommandContract(impact=CERTIFY_INVOICE_IMPACT,validation=(ValidationCheck("实际原进项专票及认证日期",validate_certify_invoice),),
        idempotency=IdempotencyDecl(key="invoice_id",source="同账原发票不可变已认证日期与真实状态，日期不同拒绝"),
        audit=lambda cmd,db,result:(AuditRecord(operation="update",entity_type=EntityType.INVOICE.value,entity_id=result.id,detail=f"认证发票 {result.invoice_no} 实际日期 {cmd.certification_date}"),))

    def replay_if_already_applied(self,db):
        return certify_replay(self,db)
    business_date_field = "certification_date"
    period_closed_action = "认证发票"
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
        if invoice.is_reversed or invoice.booked_date_l1 is not None:
            raise BusinessError(code=ErrorCode.INVOICE_LINE_EDIT_LOCKED,
                                data={"invoice_no": invoice.invoice_no})
        if invoice.certification_date_l3 is not None:
            if (invoice.certification_status_l3 == CertificationStatus.CERTIFIED
                    and _as_date(invoice.certification_date_l3) == _as_date(issue_date)):
                return invoice
            raise BusinessError(
                code=ErrorCode.READONLY_DATA,
                data={"details": "发票已认证，认证日期不可改写。"},
                ai_instruction="STOP_RETRYING. 保留已确认的认证记录。",
            )
        invoice.certification_status_l3 = CertificationStatus.CERTIFIED
        invoice.certification_date_l3 = issue_date
        db.flush()
        # GT-D07：无票采购后补专票认证后补记价税分离，票账同步；幂等，重复认证不重复入账
        _dispatch_supplement(db,cmd,invoice)
        db.flush()
        return invoice


def _dispatch_supplement(db,cmd,invoice):
    if prepare_supplement_adjustment(db,cmd.account_id,invoice) is not None:
        return dispatch(PostInvoiceSupplement(account_id=cmd.account_id,operator=cmd.operator,invoice_id=invoice.id),db)
    return None


@dataclass
class PostInvoiceSupplement(Command):
    """Only actual invoice parent commands can post the exact supplement facts."""
    business_date_field=supplement_day
    invoice_id:int=0
    contract=CommandContract(impact=SUPPLEMENT_IMPACT,validation=(ValidationCheck("已确认原发票与实际采购来源",validate_supplement_child),),
        audit=lambda cmd,db,result:(AuditRecord(operation="create",entity_type=EntityType.PURCHASE_INVOICE_SUPPLEMENT.value,entity_id=result["invoice_id"],
          detail=f"实际原采购#{result['purchase_order_id']}补票#{result['invoice_id']}价税分离，凭证#{result['move_id']}，进项{result['vat_input']}，存货调整{result['inventory_total']}，应付差额{result['payable_adjustment']}"),))


@register(PostInvoiceSupplement)
class PostInvoiceSupplementHandler(CommandHandler):
    def handle(self,cmd,db):
        invoice=db.query(models.Invoice).filter_by(account_id=cmd.account_id,id=cmd.invoice_id).one_or_none()
        return post_supplement_adjustment(db,cmd.account_id,invoice,operator=cmd.operator)


# ═══════════════════════════════════════════════════════════
# 4. CreateInvoiceWithFixedAsset — 发票+固定资产联合创建
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class CreateInvoiceWithFixedAsset(Command):
    business_date_field = lambda cmd, db: (cmd.issue_date,
        cmd.confirmed_business["actual_date"] if cmd.confirmed_business is not None else cmd.issue_date)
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

    contract = CommandContract(
        impact=ASSET_INVOICE_CREATE_IMPACT,
        validation_waiver=(
            "固资票的校验顺序同样是承重的：票号唯一 → 蓝票行规则 → 金额等式 → "
            "红票复核 → 认证结论必答。认证结论的两种真话形态（收件确认事实 / "
            "调用方显式声明）在 handler 内按同一分支判定，提到声明单上会重复加载原票。"),
        audit_waiver=(
            "本批只立契约；发票与资产日志仍在 handler 内，"
            "文案迁移随审计一族另批进行。"),
    )

    def __post_init__(self):
        # 红字发票的原票引用在构造时即为必填：与 CreateInvoice 同一契约
        if self.is_red_invoice and not self.related_original_invoice_id:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "CreateInvoiceWithFixedAsset.related_original_invoice_id",
                      "field_label": "红字发票原票ID"},
            )


def prepare_asset_invoice(cmd, db):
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
        reject_duplicate_products(cmd.items)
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

    if cmd.is_red_invoice:
        raise BusinessError(code=ErrorCode.READONLY_DATA,data={"details":"红字固资发票应登记原票并走正式原业务冲红，不能联合创建另一张资产卡片"})
    from enums import ACTIVE_ASSET_STATUSES
    if cmd.asset_status not in ACTIVE_ASSET_STATUSES or (cmd.accumulated_depreciation is not None and to_decimal(cmd.accumulated_depreciation)!=0):
        raise BusinessError(code=ErrorCode.READONLY_DATA,data={"details":"新购资产不得带无实际来源累计折旧或直接报废/冲红状态"})
    from engine_finance import FinanceEngine
    business_date = (cmd.confirmed_business['actual_date'] if cmd.confirmed_business is not None else issue_date)
    acct_conf = FinanceEngine(db,cmd.account_id)._account_config(business_date)
    enable_vat_deduction = acct_conf["enable_vat_deduction"] and cmd.invoice_type == InvoiceType.SPECIAL
    if cmd.confirmed_business is not None:
        enable_vat_deduction = enable_vat_deduction and cmd.confirmed_business['input_tax_deducted']
    acct_conf["enable_vat_deduction"] = enable_vat_deduction
    asset_original_value = amount_with_tax if not enable_vat_deduction else amount_without_tax
    if cmd.confirmed_business is not None:
        business_amount = to_decimal(cmd.confirmed_business['amount_with_tax'])
        business_tax = to_decimal(cmd.confirmed_business['tax_amount'])
        asset_original_value = business_amount - business_tax if enable_vat_deduction else business_amount
    supplier = db.query(models.Supplier).filter_by(account_id=cmd.account_id,name=cmd.counterparty_name).all() if cmd.counterparty_name else []
    if len(supplier)>1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"固定资产发票对手方有多项实际供应商主档，不能猜测"})
    return dict(invoice_no=invoice_no,invoice_code=invoice_code,amount_with_tax=amount_with_tax,
        tax_amount=tax_amount,amount_without_tax=amount_without_tax,issue_date=issue_date,start_date=start_date,
        certification=certification,red_prepared=red_prepared,business_date=business_date,acct_conf=acct_conf,
        enable_vat_deduction=enable_vat_deduction,asset_original_value=asset_original_value,
        supplier_id=supplier[0].id if supplier else None)


def asset_invoice_journal_source(cmd, prepared, asset_id=None):
    supplier_id=prepared["supplier_id"]
    return {"original_value":prepared["asset_original_value"],
        "tax_amount":(to_decimal(cmd.confirmed_business['tax_amount']) if cmd.confirmed_business else prepared["tax_amount"])
          if prepared["enable_vat_deduction"] else Decimal("0"),
        "amount_with_tax":to_decimal(cmd.confirmed_business['amount_with_tax']) if cmd.confirmed_business else prepared["amount_with_tax"],
        "asset_id":asset_id,"partner_id":supplier_id if supplier_id else asset_id,
        "partner_type":EntityType.SUPPLIER.value if supplier_id else EntityType.FIXED_ASSET.value,
        "date":_date_iso(prepared["business_date"]),"source_model":EntityType.FIXED_ASSET_PURCHASE.value,
        "source_id":asset_id,"account_config":prepared["acct_conf"],"payment_method":PaymentMethod.COMPANY}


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
        prepared=prepare_asset_invoice(cmd,db)
        invoice_no,invoice_code=prepared["invoice_no"],prepared["invoice_code"]
        amount_with_tax,tax_amount,amount_without_tax=prepared["amount_with_tax"],prepared["tax_amount"],prepared["amount_without_tax"]
        issue_date,start_date=prepared["issue_date"],prepared["start_date"]
        red_prepared,certification=prepared["red_prepared"],prepared["certification"]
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
            review_status_l1=(InvoiceReviewStatus.PENDING if cmd.is_red_invoice
                              else InvoiceReviewStatus.NOT_REQUIRED),
            related_original_invoice_id=cmd.related_original_invoice_id,
            is_red_invoice=cmd.is_red_invoice,
            **red_fields,
        )
        db.add(db_invoice)
        db.flush()
        if db_invoice.pdf_path:
            from services.attachments import bind_invoice_original
            bind_invoice_original(db, cmd.account_id, db_invoice)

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
        asset_original_value=prepared["asset_original_value"]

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
        if cmd.is_red_invoice:
            db_invoice.review_status_l1 = red_prepared["review_status"]
        db.flush()

        enforce_rules(db, ["AS-02"], {"invoice_id": db_invoice.id})

        asset_journal=asset_invoice_journal_source(cmd,prepared,db_asset.id)
        post_journal(db, cmd.account_id, EntityType.FIXED_ASSET_PURCHASE.value, asset_journal)

        log_op(db, cmd.account_id, "create", EntityType.INVOICE.value, db_invoice.id,
             f"创建固定资产发票: {db_invoice.invoice_no}", operator=cmd.operator)
        log_op(db, cmd.account_id, "create", EntityType.FIXED_ASSET.value, db_asset.id,
             f"创建固定资产: {db_asset.name}", operator=cmd.operator)

        return {EntityType.INVOICE.value: db_invoice, "asset": db_asset}


# ═══════════════════════════════════════════════════════════
# 5. ReverseInvoice — 红字发票冲红
# ═══════════════════════════════════════════════════════════

def _reverse_invoice_gate_date(cmd, db):
    """红冲入账的闸门日期：取红字发票自身的开票日期。

    闸门日期必须与入账日期同源（都是红票 issue_date_l1）：红冲凭证与库存流水
    一律落 booked_date_l1，只拦原票日期会让凭证落进已月结月份而不被拦。
    实体缺失返回 None，由命令自己的 NOT_FOUND 校验报。"""
    red_invoice = db.query(models.Invoice).filter(
        models.Invoice.id == cmd.red_invoice_id,
        models.Invoice.account_id == cmd.account_id,
    ).first()
    if not red_invoice:
        return None
    return _as_date(red_invoice.issue_date_l1)


@dataclass
class ReverseInvoice(Command):
    original_invoice_id: int = 0
    red_invoice_id: int = 0
    reason: str = ""
    cash_handling: Optional[str] = None
    contract=CommandContract(impact=REVERSE_INVOICE_IMPACT,validation=(ValidationCheck("同账原蓝红票、实际红票日及明确业务原次",validate_reverse_invoice),),
        idempotency=IdempotencyDecl(key="red_invoice_id",source="同账实际红票首次冲红原蓝票ID及不可变原次摘要"),
        confirmation=ConfirmationDecl(summary="{approval_summary}"),
        audit=lambda cmd,db,result:(AuditRecord(operation="reverse",entity_type=EntityType.INVOICE.value,entity_id=result["original_invoice"].id,
            detail=f"正式红票#{result['red_invoice'].id}冲减原蓝票#{result['original_invoice'].id} 实际记账日{result['red_invoice'].booked_date_l1}；原因{cmd.reason}",
            business_source={"model":EntityType.INVOICE.value,"id":result["original_invoice"].id,"red_invoice_id":result["red_invoice"].id,
                             "fingerprint":red_request_fingerprint(cmd)}),))

    def replay_if_already_applied(self,db):
        return replay_reverse_invoice(self,db)

    # 红冲凭证是真实写入，业务日期按上取；期间已月结由派发闸门统一拦
    business_date_field = _reverse_invoice_gate_date


@register(ReverseInvoice)
class ReverseInvoiceHandler(CommandHandler):
    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    @reads(Product.track_inventory_l3)
    # 入账日期取红票自身开票日期；原业务日与实际退货/折让日仍留在各自字段
    @reads(Invoice.issue_date_l1)
    @reads(Invoice.change_date_l1)
    @writes(Invoice.booked_date_l1)
    def handle(self, cmd: ReverseInvoice, db: Any) -> Any:
        invoice,red_invoice,order,day,_,sources=reverse_invoice_facts(db,cmd.account_id,cmd)
        red_invoice.booked_date_l1=day
        db.flush()
        enforce_rules(db,["AS-06"],{"invoice_id":red_invoice.id})
        child_names={n for n,_ in sources};cascade_result=[]
        if "PostRedInvoiceAdjustment" in child_names:
            result=dispatch(PostRedInvoiceAdjustment(account_id=cmd.account_id,operator=cmd.operator,
                original_invoice_id=invoice.id,red_invoice_id=red_invoice.id),db)
            cascade_result.extend(result["details"])
        elif "CancelOrder" in child_names:
            from ._order import CancelOrder
            dispatch(CancelOrder(account_id=cmd.account_id,operator=cmd.operator,order_type="sale" if invoice.related_order_type=="sale_order" else "purchase",
                order_id=order.id,cash_handling=None,reversal_date=datetime.combine(day,datetime.min.time()),red_invoice_id=red_invoice.id),db)
            cascade_result.append(f"真实原订单#{order.id}按红票实际日期冲红")
        elif "ReverseExpense" in child_names:
            from commands.cash_commands import ReverseExpense
            dispatch(ReverseExpense(account_id=cmd.account_id,operator=cmd.operator,expense_id=order.id,
                 cash_handling=None,reversal_date=day),db)
            cascade_result.append(f"真实原费用#{order.id}按红票实际日期冲红")
        elif "ReverseFixedAssetPurchase" in child_names:
            from commands.fixed_asset_commands import ReverseFixedAssetPurchase
            dispatch(ReverseFixedAssetPurchase(account_id=cmd.account_id,operator=cmd.operator,asset_id=order.id,
                 reversal_date=day),db)
            cascade_result.append(f"实际原购入资产#{order.id}按红票实际日期冲红")
        else:
            cascade_result.append("已核实际原业务无新增反向；只登记真实红票税务事实")
        if red_covers_original(db,invoice):
            invoice.is_reversed=True;invoice.reversed_at=datetime.now()
        else:
            invoice.is_reversed=False;invoice.reversed_at=None
        db.flush()
        return {"original_invoice":invoice,"red_invoice":red_invoice,"cascade":cascade_result}


@dataclass
class PostRedInvoiceAdjustment(Command):
    """Actual red lines only; the existing inventory/return engine writes once."""
    business_date_field=_reverse_invoice_gate_date
    original_invoice_id:int=0
    red_invoice_id:int=0
    contract=CommandContract(impact=POST_RED_ADJUSTMENT_IMPACT,validation=(ValidationCheck("实际原蓝票原红票与原行来源",validate_red_adjustment),),
        audit=lambda cmd,db,result:(AuditRecord(operation="post_red_adjustment",entity_type=EntityType.INVOICE.value,entity_id=result["red_invoice_id"],
            detail=f"红票#{result['red_invoice_id']}实际原蓝票#{result['original_invoice_id']}按行记账，凭证#{result['move_id']}",
            business_source={"model":EntityType.INVOICE.value,"id":result["red_invoice_id"],"original_invoice_id":result["original_invoice_id"],"voucher_id":result["move_id"]}),))


@register(PostRedInvoiceAdjustment)
class PostRedInvoiceAdjustmentHandler(CommandHandler):
    def handle(self,cmd,db):
        from commands.impact_runtime import actual_auth_scope
        from ._red_cascade import cascade_red_lines
        scope=actual_auth_scope(db,cmd.account_id,write=False)
        old,red,order,*_=red_line_facts(db,scope,cmd)
        details=cascade_red_lines(db,cmd.account_id,cmd.operator,old,red,order)
        move=db.query(models.AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=EntityType.INVOICE.value,
            source_id=red.id,is_reversal=False,state="posted",move_type=EntityType.SALE_RETURN.value if old.related_order_type=="sale_order" else EntityType.PURCHASE_RETURN.value).one_or_none()
        if move is None:raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"没有实际按行红票财务凭证"})
        return {"red_invoice_id":red.id,"original_invoice_id":old.id,"move_id":move.id,"details":details}


# ═══════════════════════════════════════════════════════════
# 6. UpdateAssetWithInvoice — 资产更新联动发票
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateAssetWithInvoice(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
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

    contract = CommandContract(
        impact=ASSET_INVOICE_UPDATE_IMPACT,
        validation=(ValidationCheck("owned_asset_invoice", validate_asset_invoice_update),),
        audit=lambda cmd, db, result: (),  # 唯一实际卡片子负责真实审计。
    )


@register(UpdateAssetWithInvoice)
class UpdateAssetWithInvoiceHandler(CommandHandler):
    def handle(self, cmd: UpdateAssetWithInvoice, db: Any) -> Any:
        asset, invoice = validate_asset_invoice_update(cmd, db)

        # 两个卡片入口共用相同字段、值域与权限，发票始终只读。
        from commands.fixed_asset_commands import UpdateFixedAsset

        changes = {key: value for key, value in (
            ("original_value", cmd.original_value), ("start_date", cmd.start_date),
            ("status", cmd.status), ("name", cmd.name), ("category", cmd.category),
            ("salvage_rate", cmd.salvage_rate), ("useful_life", cmd.useful_life),
            ("depreciation_method", cmd.depreciation_method),
        ) if value is not None}
        card = UpdateFixedAsset(account_id=cmd.account_id, operator=cmd.operator,
                                asset_id=asset.id, changes=changes)
        dispatch(card, db)
        return {"asset": asset, EntityType.INVOICE.value: invoice}

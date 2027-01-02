"""税务申报：增值税/企业所得税/资产折旧明细"""

from __future__ import annotations

from services.tax_declaration_versions import active_version

from datetime import date, datetime, timedelta
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy import and_, func as sqlfunc, or_

import models
from enums import (InvoiceDirection, InvoiceType, OrderSourceKind, OrderStatus,
                   CertificationStatus, TaxpayerType, AccountMoveState)
from services.taxpayer_history import identity_segments, resolve_identity_record
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from utils.period import (month_period_to_quarter, period_end_date, quarter_bounds,
                          quarter_period)
from errors import BusinessError, ErrorCode
from accounting_engine import AccountingEngine
from policy.entity_profile import load_account_with_profile, load_profile, build_profile
from services.taxpayer_history import resolve_identity_for_period_by_account
from policy.policy_engine import calculate_income_tax as policy_income_tax
from policy.taxpayer_context import vat_declaration_period_of, vat_filing_cycle_for_type
from enums import VatFilingCycle
from utils.period import month_period_of, next_month_start, quarter_period_of
from policy.qualification import resolve_filing_qualification
from policy.vat_facts import resolve_small_scale_vat_policy, validate_small_scale_invoice_rate
from models_finance import (
    LedgerAccount, AccountMove, AccountMoveLine,
    VATDeclaration, SurchargeDeclaration, IncomeTaxDeclaration,
)
from lineage import reads
from account_codes import CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE, VAT_INPUT, VAT_OUTPUT, VAT_UNPAID, VAT_UNPAID_TRANSFER
from operation_result import EntityType
from models import FixedAsset, FixedAssetDepreciation, Invoice, SaleItem, TaxpayerTypeHistory

_engine = AccountingEngine()


def _require_asset_category(asset) -> str:
    """资产类别是申报表明细的真相源字段：缺值即拒，不写中性值顶替（§2.9）。

    这一列会进 A201020 资产折旧明细表并落库，不是展示占位文案；写「固定资产」
    会让税局看到的是一个没填过的类别，而系统内部却当它已经填过。
    """
    category = (asset.category or '').strip()
    if not category:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "asset.category", "field_label": "资产类别"},
        )
    return category

# 小规模销项发票的可用税率由政策层按所属期给出；CRUD 只调用校验，不内置税率表。


def _quarter_range(year: int, quarter: int):
    return quarter_bounds(year, quarter)


def compute_carry_forward(db, account, start_date, profile=None):
    """计算一般纳税人上期期末留抵税额。小规模纳税人返回 0。"""
    if not account:
        return Decimal("0")
    # 留抵属于一般纳税人属期：优先复用调用方已有的所属期画像。
    if profile is None:
        profile = load_profile(db, account.id, ref_date=start_date.date())
    if profile.vat_type != "general":
        return Decimal("0")
    from crud.finance._snapshot import LedgerSnapshot
    snapshot = LedgerSnapshot(db, account.id, bs_cutoff=start_date - timedelta(seconds=1))
    return opening_vat_credit(snapshot, start_date)


def opening_vat_credit(snapshot, start):
    """截至所属段前一日，转出未交的借方已抵销历史应纳额。"""
    cutoff = start - timedelta(seconds=1)
    credit = (snapshot.bal_at(VAT_INPUT, cutoff)
              + snapshot.bal_at(VAT_UNPAID_TRANSFER, cutoff)
              - snapshot.crd_at(VAT_OUTPUT, cutoff))
    return max(credit, Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)


def calculate_vat_segment(db, account, start, segment, *, threshold_basis_l1=None):
    """按所属段身份和起始日取留抵、选政策。申报单一属期传入整段汇总。"""
    from policy.policy_engine import calculate_vat

    profile = segment["profile"]
    carry = compute_carry_forward(db, account, start, profile)
    result = calculate_vat(
        profile=profile, total_revenue_l1=segment["output_total"],
        input_tax_l1=segment["input_tax_l1"], output_tax_l1=segment["output_tax_l1"],
        ordinary_revenue=segment["ordinary_revenue"],
        special_revenue_1pct=segment["special_revenue_1pct"],
        special_revenue_3pct=segment["special_revenue_3pct"],
        carry_forward_l1=carry, ref_date=start.date(),
        filing_cycle=vat_filing_cycle_for_type(account, profile.vat_type),
        threshold_basis_l1=threshold_basis_l1,
    )
    return carry, result


def vat_segments(db, account, agg):
    """同一期间逐段计算，报表、向导共用应纳额和留抵合计。"""
    segments = []
    payable = Decimal("0")
    credit = Decimal("0")
    from services.vat_periods import resolve_vat_period
    monthly_seen = set()
    quarterly_basis = {}
    for segment in agg["segments"]:
        profile = segment["profile"]
        cycle = vat_filing_cycle_for_type(account, profile.vat_type)
        # 季度展示是月报纳税人的三个月度口径合计；同月相邻相同身份只算一次，
        # 原有一般纳税人/季度小规模不改变其既有汇总路径。
        if (profile.vat_type == TaxpayerType.SMALL_SCALE
                and cycle == VatFilingCycle.MONTHLY):
            cursor = segment["start"]
            end = segment["end_exclusive"]
            parts = []
            while cursor < end:
                label = month_period_of(cursor.date())
                resolved = resolve_vat_period(db, account.id, label, taxpayer_type=profile.vat_type)
                boundary = min(end, datetime.combine(next_month_start(cursor.date()), datetime.min.time()))
                if label not in monthly_seen:
                    part = aggregate_vat_invoices(
                        db, account.id, resolved["start_at"], resolved["end_at"],
                        account=account, profile=profile)
                    parts.extend(part["segments"])
                    monthly_seen.add(label)
                cursor = boundary
        else:
            parts = [segment]
        for part in parts:
            basis = None
            if (profile.vat_type == TaxpayerType.SMALL_SCALE
                    and cycle == VatFilingCycle.QUARTERLY):
                label = quarter_period_of(part["start"].date())
                resolved = resolve_vat_period(db, account.id, label, taxpayer_type=profile.vat_type)
                if (part["start"], part["end_exclusive"]) != (resolved["start_at"], resolved["end_at"]):
                    if label not in quarterly_basis:
                        full = aggregate_vat_invoices(
                            db, account.id, resolved["start_at"], resolved["end_at"],
                            account=account, profile=profile)
                        quarterly_basis[label] = full["output_total"]
                    basis = quarterly_basis[label]
            carry, result = calculate_vat_segment(db, account, part["start"], part,
                                                  threshold_basis_l1=basis)
            payable += result.tax_payable
            credit += carry
            segments.append((part, result))
    return payable, credit, segments


def compute_vat_transfer_out_ytd(db, account_id, year, quarter):
    """对账用的年初至本季末转出未交增值税贷方发生额。无转出记录时留空。"""
    _, end_exclusive = _quarter_range(year, quarter)
    account = db.get(models.Account, account_id)
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)
    from finance_integration import get_existing_ledger
    ledger = get_existing_ledger(db, account_id)
    if ledger is None:
        raise BusinessError(
            code=ErrorCode.LEDGER_NOT_INITIALIZED,
            data={"account_id": account_id, "account_code": account.code, "account_name": account.name},
        )
    total = db.query(sqlfunc.sum(AccountMoveLine.credit_l2)).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
    ).filter(
        AccountMove.ledger_id == ledger.id,
        LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code == VAT_UNPAID,
        AccountMove.source_type == EntityType.VAT_TRANSFER_OUT.value,
        AccountMove.state == "posted",
        AccountMove.date_l1 >= date(year, 1, 1),
        AccountMove.date_l1 < end_exclusive.date(),
    ).scalar()
    return total.quantize(Q2, rounding=ROUND_HALF_UP) if total is not None else None


_SEGMENT_SUM_KEYS = (
    "output_total", "ordinary_revenue", "ordinary_tax_l1", "special_revenue",
    "special_revenue_1pct", "special_revenue_3pct", "special_tax_1pct",
    "special_tax_3pct", "output_tax_l1", "uninvoiced_revenue",
    "uninvoiced_tax_l1", "input_total", "input_tax_l1",
)



def _require_linked_sale_return_evidence(db, account_id, start_date, end_date_exclusive, out_invoices):
    """A real booked return cannot disappear merely because blue invoices reclassify revenue.

    For a no-invoice sale with blue evidence, a manual physical return may have
    provisional tax rather than a booked red invoice. The immutable return
    allocations link to its actual red invoice when one was supplied. Only that
    exact, already counted red invoice establishes the return in this VAT period.
    A different date or missing/ambiguous evidence requires reconciliation, not
    a guessed tax adjustment. Evaluate return dates within this period only.
    """
    from finance_integration import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return
    blue_orders = db.query(models.Invoice.related_order_id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.direction == InvoiceDirection.OUT,
        models.Invoice.is_red_invoice.is_(False),
        models.Invoice.related_order_type == EntityType.SALE_ORDER.value,
        models.Invoice.issue_date_l1 < end_date_exclusive,
    )
    returns = db.query(models.SaleReturn).join(
        models.SaleOrder, models.SaleReturn.original_order_id == models.SaleOrder.id,
    ).filter(
        models.SaleOrder.account_id == account_id,
        models.SaleOrder.source_type == OrderSourceKind.NO_INVOICE,
        models.SaleOrder.id.in_(blue_orders),
        models.SaleReturn.ledger_id == ledger_id,
        models.SaleReturn.status == AccountMoveState.POSTED,
        models.SaleReturn.return_date_l1 >= start_date,
        models.SaleReturn.return_date_l1 < end_date_exclusive,
    ).all()
    period_red = {row.id: row for row in out_invoices if row.is_red_invoice}
    used_red_ids = set()
    for document in returns:
        def unresolved():
            raise BusinessError(ErrorCode.REPORT_CONTRACT_INVALID, data={
                "details": f"无票销售单 {document.original_order_id} 的已过账退货单 {document.id} "
                           "尚无可核对的本期红票及价税来源；请先核对实际退货、原期申报和红票调整，不自动猜税。"
            })

        voucher = db.query(AccountMove).filter_by(
            ledger_id=ledger_id, source_type=EntityType.SALE_RETURN.value,
            source_id=document.id, state=AccountMoveState.POSTED, is_reversal=False,
        ).all()
        if (len(voucher) != 1 or voucher[0].id != document.move_id
                or voucher[0].date_l1 != document.return_date_l1.date()):
            unresolved()
        if db.query(AccountMove.id).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.state == AccountMoveState.POSTED,
            AccountMove.is_reversal.is_(True),
            AccountMove.reversed_entry_id == voucher[0].id,
            AccountMove.date_l1 < end_date_exclusive.date(),
        ).first():
            unresolved()
        allocations = db.query(models.ReturnAllocation).filter_by(
            account_id=account_id, order_type=EntityType.SALE_ORDER.value,
            order_id=document.original_order_id, return_type=EntityType.SALE_RETURN.value,
            return_id=document.id, return_date=document.return_date_l1.date(),
        ).all()
        if (not document.items or not allocations or len(allocations) != len(document.items)
                or {row.product_id: row.quantity_l1 for row in document.items}
                != {row.product_id: row.quantity for row in allocations}):
            unresolved()
        red_ids = set()
        for allocation in allocations:
            basis = allocation.basis_json
            if (not isinstance(basis, dict) or basis.get("tax_source") != "red_invoice"
                    or basis.get("red_invoice_pending") is not False
                    or type(basis.get("red_invoice_id")) is not int):
                unresolved()
            red_ids.add(basis["red_invoice_id"])
        if len(red_ids) != 1:
            unresolved()
        red_id = next(iter(red_ids))
        red = period_red.get(red_id)
        if (red is None or red_id in used_red_ids
                or red.booked_date_l1 != document.return_date_l1.date()
                or red.related_original_invoice_id is None
                or red.amount_with_tax_l1 is None or red.amount_without_tax_l1 is None
                or red.tax_amount_l1 is None or document.total_with_tax_l1 is None
                or any(row.total_price_l1 is None for row in document.items)):
            unresolved()
        original = db.query(models.Invoice.id).filter_by(
            id=red.related_original_invoice_id, account_id=account_id,
            direction=InvoiceDirection.OUT, is_red_invoice=False,
            related_order_type=EntityType.SALE_ORDER.value,
            related_order_id=document.original_order_id,
        ).first()
        gross = document.total_with_tax_l1
        net = sum((row.total_price_l1 for row in document.items), Decimal("0"))
        if (original is None or gross <= 0 or not 0 <= net <= gross
                or red.amount_with_tax_l1 != -gross or red.amount_without_tax_l1 != -net
                or red.tax_amount_l1 != net - gross):
            unresolved()
        used_red_ids.add(red_id)

def _linked_uninvoiced_sales(db: Session, account_id: int, invoices, start_date, end_date_exclusive):
    """Amounts already represented by actual blue invoices in this same source period.

    The original no-invoice order remains an accounting fact after an invoice
    is linked. Count its *unbilled remainder*, not both that order and its
    invoices. A later-period invoice needs reconciliation of the original VAT
    declaration; an aggregate declaration alone does not prove that this
    particular order was reported. Do not invent that evidence.
    """
    linked = [
        inv for inv in invoices
        if not inv.is_red_invoice and inv.related_order_type == EntityType.SALE_ORDER.value
        and inv.related_order_id is not None
    ]
    if not linked:
        return {}
    ids = {inv.related_order_id for inv in linked}
    sales = db.query(models.SaleOrder).filter(
        models.SaleOrder.account_id == account_id,
        models.SaleOrder.id.in_(ids),
        models.SaleOrder.source_type == OrderSourceKind.NO_INVOICE,
    ).all()
    by_id = {sale.id: sale for sale in sales}
    amounts = {}
    for inv in linked:
        sale = by_id.get(inv.related_order_id)
        if sale is None:
            continue  # Invoice-generated orders are already represented by their invoices.
        if (sale.status != OrderStatus.COMPLETED or sale.sale_date_l1 is None
                or not start_date <= sale.sale_date_l1 < end_date_exclusive):
            raise BusinessError(ErrorCode.REPORT_CONTRACT_INVALID, data={
                "details": f"无票销售单 {sale.id} 补票跨所属期或原单状态未核，请先核对原期申报和补票调整，不能重复计税。"
            })
        if (inv.amount_without_tax_l1 is None or inv.tax_amount_l1 is None
                or inv.amount_with_tax_l1 is None or sale.total_price_l1 is None
                or sale.tax_amount_l1 is None):
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={
                "field": "invoice_or_sale_amount", "field_label": "原销售单及补票实际价税金额",
            })
        net, tax, gross = (_d(inv.amount_without_tax_l1), _d(inv.tax_amount_l1),
                           _d(inv.amount_with_tax_l1))
        if net < 0 or tax < 0 or gross != net + tax:
            raise BusinessError(ErrorCode.REPORT_CONTRACT_INVALID, data={
                "details": f"发票 {inv.id} 的实际价税金额不一致，请核对原票。"
            })
        prev_net, prev_tax = amounts.get(sale.id, (Decimal("0"), Decimal("0")))
        amounts[sale.id] = (prev_net + net, prev_tax + tax)
        original_tax = _d(sale.tax_amount_l1)
        original_net = _d(sale.total_price_l1) - original_tax
        if amounts[sale.id][0] > original_net or amounts[sale.id][1] > original_tax:
            raise BusinessError(ErrorCode.REPORT_CONTRACT_INVALID, data={
                "details": f"无票销售单 {sale.id} 的累计补票金额超过原单，请核对原票及实际分票。"
            })
    return amounts


def _aggregate_identity(db: Session, account_id: int, start_date: datetime,
                        end_date_exclusive: datetime, account, profile) -> dict:
    """单一身份区间内的发票汇总；调用方保证区间不跨身份边界。"""
    if account is None or profile is None:
        account, profile = load_account_with_profile(
            db, account_id, ref_date=start_date.date())
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

    effective_invoice = or_(
        models.Invoice.is_red_invoice == False,
        and_(
            models.Invoice.is_red_invoice == True,
            models.Invoice.booked_date_l1.isnot(None),
        ),
    )
    out_invoices = db.query(models.Invoice).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.direction == InvoiceDirection.OUT,
        models.Invoice.issue_date_l1 >= start_date,
        models.Invoice.issue_date_l1 < end_date_exclusive,
        effective_invoice,
    ).all()

    _require_linked_sale_return_evidence(db, account_id, start_date, end_date_exclusive, out_invoices)

    output_total = Decimal('0')
    ordinary_revenue = Decimal('0')
    ordinary_tax_l1 = Decimal('0')
    special_revenue = Decimal('0')
    special_revenue_1pct = Decimal('0')
    special_revenue_3pct = Decimal('0')
    special_tax_1pct = Decimal('0')
    special_tax_3pct = Decimal('0')
    output_tax_l1 = Decimal('0')
    # 画像取所属期身份（上方 load_account_with_profile 已按 ref_date 解析历史身份），
    # 防止主体类型变更后回溯属期误用当前身份。
    is_small_scale = profile.vat_type != TaxpayerType.GENERAL
    vat_policy = resolve_small_scale_vat_policy(start_date.date()) if is_small_scale else None
    for inv in out_invoices:
        rev = _d(inv.amount_without_tax_l1)
        tax = _d(inv.tax_amount_l1)
        rate = _d(inv.tax_rate_l1)
        output_total += rev
        output_tax_l1 += tax
        # 按发票类型 + 税率拆分：小规模普票可享受免税，专票按交易选择 1%/3%。
        # 国家税务总局公告2026年第4号把放弃免税/减税绑定在“开具专票”上，
        # 因此 invoice_type=special + 票面 tax_rate_l1 已能表达，无需新增可空字段。
        if inv.invoice_type == InvoiceType.SPECIAL:
            if is_small_scale:
                validate_small_scale_invoice_rate(vat_policy, inv.invoice_type, rate, inv.invoice_no)
                if rate == vat_policy.reduced_rate:
                    special_revenue_1pct += rev
                    special_tax_1pct += tax
                elif rate == vat_policy.standard_rate:
                    special_revenue_3pct += rev
                    special_tax_3pct += tax
            special_revenue += rev
        else:
            if is_small_scale:
                validate_small_scale_invoice_rate(vat_policy, inv.invoice_type, rate, inv.invoice_no)
            ordinary_revenue += rev
            ordinary_tax_l1 += tax

    # 无票销售（不开票但真实发生）：销售额与销项税额取销售单自身的 L1/L2 事实，
    # 并入「未开票收入」口径。凭证与申报同源——两者都来自同一张销售单的
    # total_price_l1 / tax_amount_l1，不做第二套推算。
    # 状态过滤与凭证侧同口径（_event_handlers：SUSPENDED 直接 return，不生成凭证、
    # 不产生 stock_moves）：挂起=未来属期单据未入账，报表也不得计入，否则同一事实
    # 两套口径（GT-D08）。
    no_invoice_sales = db.query(models.SaleOrder).filter(
        models.SaleOrder.account_id == account_id,
        models.SaleOrder.source_type == OrderSourceKind.NO_INVOICE,
        models.SaleOrder.status == OrderStatus.COMPLETED,
        models.SaleOrder.sale_date_l1 >= start_date,
        models.SaleOrder.sale_date_l1 < end_date_exclusive,
    ).all()
    linked_amounts = _linked_uninvoiced_sales(db, account_id, out_invoices, start_date, end_date_exclusive)
    uninvoiced_revenue = Decimal('0')
    uninvoiced_tax_l1 = Decimal('0')
    for sale in no_invoice_sales:
        tax = _d(sale.tax_amount_l1)
        rev = (_d(sale.total_price_l1) - tax).quantize(Q2, rounding=ROUND_HALF_UP)
        billed_net, billed_tax = linked_amounts.get(sale.id, (Decimal("0"), Decimal("0")))
        rev -= billed_net
        tax -= billed_tax
        uninvoiced_revenue += rev
        uninvoiced_tax_l1 += tax
        output_total += rev
        output_tax_l1 += tax
        ordinary_revenue += rev
        ordinary_tax_l1 += tax

    input_total = Decimal('0')
    input_tax_l1 = Decimal('0')
    in_invoices = []
    if profile.vat_type == TaxpayerType.GENERAL:
        in_invoices = db.query(models.Invoice).filter(
            models.Invoice.account_id == account_id,
            models.Invoice.direction == InvoiceDirection.IN,
            models.Invoice.issue_date_l1 >= start_date,
            models.Invoice.issue_date_l1 < end_date_exclusive,
            effective_invoice,
        ).all()
        for inv in in_invoices:
            # 进项抵扣：仅已认证的增值税专用发票
            if inv.invoice_type == InvoiceType.SPECIAL and inv.certification_status_l3 == CertificationStatus.CERTIFIED:
                input_total += _d(inv.amount_without_tax_l1)
                input_tax_l1 += _d(inv.tax_amount_l1)

    return {
        "account": account,
        "profile": profile,
        "out_invoices": out_invoices,
        "in_invoices": in_invoices,
        "output_total": output_total,
        "ordinary_revenue": ordinary_revenue,
        "ordinary_tax_l1": ordinary_tax_l1,
        "special_revenue": special_revenue,
        "special_revenue_1pct": special_revenue_1pct,
        "special_revenue_3pct": special_revenue_3pct,
        "special_tax_1pct": special_tax_1pct,
        "special_tax_3pct": special_tax_3pct,
        "output_tax_l1": output_tax_l1,
        "uninvoiced_revenue": uninvoiced_revenue,
        "uninvoiced_tax_l1": uninvoiced_tax_l1,
        "input_total": input_total,
        "input_tax_l1": input_tax_l1,
    }


def _merge_identity_aggregates(account, results: list) -> dict:
    merged = {
        "account": account,
        "profile": results[-1]["profile"],
        "out_invoices": [],
        "in_invoices": [],
    }
    for key in _SEGMENT_SUM_KEYS:
        merged[key] = sum((item[key] for item in results), Decimal("0"))
    for item in results:
        merged["out_invoices"].extend(item["out_invoices"])
        merged["in_invoices"].extend(item["in_invoices"])
    return merged


@reads(TaxpayerTypeHistory.taxpayer_type_l3)
@reads(Invoice.certification_status_l3)
@reads(Invoice.amount_without_tax_l1)
@reads(Invoice.tax_amount_l1)
def aggregate_vat_invoices(db: Session, account_id: int, start_date: datetime, end_date_exclusive: datetime,
                           account=None, profile=None):
    """汇总一个增值税属期内的发票数据（销项 + 进项抵扣）—— 单一真相源。

    报表、申报快照与税务核对共用同一份发票汇总与进项抵扣口径。

    日期边界：左闭右开 [start_date, end_date_exclusive)。
    进项抵扣规则：仅一般纳税人，且仅已认证的增值税专用发票可抵扣。

    不传 profile 时按 identity_segments 切窗，逐段用各自身份汇总后相加；
    返回的 segments 供调用方按段计算税额，profile 为期间末身份。
    显式传 profile 表示调用方已确认整段属同一身份，不做切分。

    取数口径：销项 = 销项发票票面 + 无票销售单（SaleOrder.source_type='no_invoice'，
    销售额取含税合计减销项税额）；无票部分单列在 uninvoiced_revenue，供申报表
    「未开票销售额」栏次使用。两条来源都是 L1 外部事实，不按收入总额另算销项。
    """
    if profile is not None:
        if account is None:
            account, profile = load_account_with_profile(
                db, account_id, ref_date=start_date.date())
        result = _aggregate_identity(
            db, account_id, start_date, end_date_exclusive, account, profile)
        result["segments"] = [{
            "start": start_date,
            "end_exclusive": end_date_exclusive,
            "taxpayer_type": profile.vat_type,
            "profile": profile,
            **{key: result[key] for key in _SEGMENT_SUM_KEYS},
        }]
        return result

    if account is None:
        account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

    identity_rows = identity_segments(
        db, account, start_date.date(), end_date_exclusive.date())
    if not identity_rows:
        _, profile = load_account_with_profile(
            db, account_id, ref_date=start_date.date())
        result = _aggregate_identity(
            db, account_id, start_date, end_date_exclusive, account, profile)
        result["segments"] = [{
            "start": start_date,
            "end_exclusive": end_date_exclusive,
            "taxpayer_type": profile.vat_type,
            "profile": profile,
            **{key: result[key] for key in _SEGMENT_SUM_KEYS},
        }]
        return result

    results = []
    for segment_start, segment_end, taxpayer_type, _record in identity_rows:
        segment_dt_start = datetime.combine(segment_start, datetime.min.time())
        segment_dt_end = datetime.combine(segment_end, datetime.min.time())
        segment_account, segment_profile = load_account_with_profile(
            db, account_id, ref_date=segment_start)
        result = _aggregate_identity(
            db, account_id, segment_dt_start, segment_dt_end,
            segment_account, segment_profile)
        results.append((result, segment_dt_start, segment_dt_end,
                        taxpayer_type, segment_profile))

    if len(results) == 1:
        merged = results[0][0]
    else:
        merged = _merge_identity_aggregates(account, [item[0] for item in results])
    merged["segments"] = [{
        "start": result[1],
        "end_exclusive": result[2],
        "taxpayer_type": result[3],
        "profile": result[4],
        **{key: result[0][key] for key in _SEGMENT_SUM_KEYS},
    } for result in results]
    return merged


def resolve_declaration_periods(db: Session, account_id: int, period: str):
    """把 YYYY-MM 核对月解析成三张申报快照各自使用的属期。

    核对月按月末身份归类：月中切换后，切换后的月度申报属于该月。
    增值税/附加税：一般纳税人按月（YYYY-MM），小规模按季（YYYY-Qn）；
    企业所得税预缴始终按季（YYYY-Qn）。
    """
    income_period = month_period_to_quarter(period)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    identity = resolve_identity_record(db, account, period_end_date(period))
    vat_period = vat_declaration_period_of(account, period_end_date(period),
                                         taxpayer_type=identity["taxpayer_type_l3"])
    return vat_period, income_period


def load_declared_values(db: Session, account_id: int, period: str) -> dict:
    """按核对月自动装载三张申报快照中的外部申报值。

    只返回确实存在的申报项；缺失的键交给 TaxCheckEngine 记为 no_data，
    不能用 0 猜测未申报。

    vat 外部对照基准双轨（#157）：有实际申报数（declared_vat_l1）按实际数，
    缺证回落计算建议 vat_payable_l1，与缴款基准 declared_amount_for 同口径；
    建议值仍经 declaration_status（derive_tax_status.suggested_amount）并列可见。
    """
    vat_period, income_period = resolve_declaration_periods(db, account_id, period)
    return load_declared_values_for(db, account_id, vat_period, income_period)


# 缴款核对的外部申报值装载：三张申报表的数字真相源在此统一读出
@reads(VATDeclaration.total_revenue_l1)
@reads(VATDeclaration.output_tax_l1)
@reads(VATDeclaration.output_tax_special_l1)
@reads(VATDeclaration.input_tax_l1)
@reads(VATDeclaration.declared_vat_l1)
@reads(VATDeclaration.vat_payable_l1)
@reads(SurchargeDeclaration.total_l1)
@reads(IncomeTaxDeclaration.actual_tax_payable_l1)
@reads(IncomeTaxDeclaration.actual_profit_l1)
def load_declared_values_for(db: Session, account_id: int,
                             vat_period: str, income_period: str) -> dict:
    """按显式申报属期装载外部申报值（供分段核对逐段取各自的快照）。

    与 load_declared_values 同一双轨口径，只是属期由调用方（身份段）指定，
    不再按月末身份二选一；缺失的键不返回，交给核对引擎记为 no_data。
    """
    declared = {}

    vat = db.query(VATDeclaration).filter(active_version(VATDeclaration),
        VATDeclaration.account_id == account_id,
        VATDeclaration.period == vat_period,
    ).first()
    if vat:
        declared["sales"] = _d(vat.total_revenue_l1)
        # 销项核对外部对照只有一个键 output_vat，按该属期快照的身份取口径：
        # 一般纳税人取票面税额合计；小规模只认专票票面税额（普票与无票销售不进基数）。
        # 存量小规模快照专票拆分为 NULL 时不出键，交给核对引擎记 no_data（缺失不猜 0）。
        if vat.taxpayer_type == TaxpayerType.SMALL_SCALE:
            if vat.output_tax_special_l1 is not None:
                declared["output_vat"] = _d(vat.output_tax_special_l1)
        else:
            declared["output_vat"] = _d(vat.output_tax_l1)
        declared["input_vat"] = _d(vat.input_tax_l1)
        payable = (_d(vat.declared_vat_l1) if vat.declared_vat_l1 is not None
                   else _d(vat.vat_payable_l1))
        declared["unpaid_vat"] = payable
        declared["vat_payable_l1"] = payable

    surcharge = db.query(SurchargeDeclaration).filter(active_version(SurchargeDeclaration),
        SurchargeDeclaration.account_id == account_id,
        SurchargeDeclaration.period == vat_period,
    ).first()
    if surcharge:
        declared["surcharge"] = _d(surcharge.total_l1)

    income = db.query(IncomeTaxDeclaration).filter(active_version(IncomeTaxDeclaration),
        IncomeTaxDeclaration.account_id == account_id,
        IncomeTaxDeclaration.period == income_period,
    ).first()
    if income:
        # 官方实际应纳未录入（新口径缺项）不出键，交给核对引擎记 no_data；
        # 不能拿系统测算值或 0 顶替缺失的官方数。
        if income.actual_tax_payable_l1 is not None:
            declared["income_tax"] = _d(income.actual_tax_payable_l1)
        declared["gross_profit"] = _d(income.actual_profit_l1)

    return declared


# 缴款基准取数：vat 双轨（实际申报数优先、缺证回落建议值）、附加税按合计
@reads(VATDeclaration.declared_vat_l1)
@reads(VATDeclaration.vat_payable_l1)
@reads(SurchargeDeclaration.total_l1)
def declared_amount_for(db: Session, account_id: int, tax_type: str, period: str):
    """返回 (申报快照 ID, 缴款基准金额)；未申报返回 (None, None)。

    vat 双轨基准：有实际申报数（declared_vat_l1）按实际数等额校验；
    缺证回落计算建议 vat_payable_l1，行为与引入前一致。
    """
    if tax_type == "vat":
        row = db.query(VATDeclaration).filter(active_version(VATDeclaration),
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == period,
        ).first()
        if row is None:
            return None, None
        if row.declared_vat_l1 is not None:
            return (row.id, _d(row.declared_vat_l1))
        return (row.id, _d(row.vat_payable_l1))
    if tax_type == "surcharge":
        row = db.query(SurchargeDeclaration).filter(active_version(SurchargeDeclaration),
            SurchargeDeclaration.account_id == account_id,
            SurchargeDeclaration.period == period,
        ).first()
        return (row.id, _d(row.total_l1)) if row else (None, None)
    if tax_type == "income_tax":
        row = db.query(IncomeTaxDeclaration).filter(active_version(IncomeTaxDeclaration),
            IncomeTaxDeclaration.account_id == account_id,
            IncomeTaxDeclaration.period == period,
        ).first()
        if row is None:
            return None, None
        # 应补（退）事实未录入（新口径缺项）返回 None：快照存在但缴款基准未知，
        # 不拿 0 或系统测算值顶替（转正闸只看快照是否存在，不受影响）。
        return (row.id, None if row.tax_supplement_l1 is None else _d(row.tax_supplement_l1))
    return None, None


def tax_paid_amount(db: Session, account_id: int, tax_type: str, period: str) -> Decimal:
    """归属到某税种/属期的实际缴款净额（红冲负数为反向记录）。"""
    total = db.query(sqlfunc.coalesce(sqlfunc.sum(models.Payment.amount_l1), 0)).filter(
        models.Payment.account_id == account_id,
        models.Payment.payment_type == "tax",
        models.Payment.tax_type == tax_type,
        models.Payment.tax_period == period,
    ).scalar()
    return _d(total).quantize(Q2, rounding=ROUND_HALF_UP)


# 附加税缴款的借方拆行按三项附加申报数等额拆分
@reads(SurchargeDeclaration.urban_construction_tax_l1)
@reads(SurchargeDeclaration.education_surcharge_l1)
@reads(SurchargeDeclaration.local_education_surcharge_l1)
def _tax_debit_lines(db: Session, account_id: int, tax_type: str, period: str,
                     declared: Decimal) -> list[dict]:
    """返回缴款将生成的借方行；与缴款校验共用 services.tax_payment_lines。"""
    from services.tax_payment_lines import derive_tax_debit_lines

    if tax_type == "vat":
        vat = db.query(VATDeclaration).filter(active_version(VATDeclaration),
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == period,
        ).first()
        vat_type = vat.taxpayer_type if vat else load_profile(db, account_id).vat_type
        return derive_tax_debit_lines("vat", declared, vat_type=vat_type)
    if tax_type == "surcharge":
        row = db.query(SurchargeDeclaration).filter(active_version(SurchargeDeclaration),
            SurchargeDeclaration.account_id == account_id,
            SurchargeDeclaration.period == period,
        ).first()
        if not row:
            return []
        components = [
            (CITY_CONSTRUCTION_TAX_PAYABLE, row.urban_construction_tax_l1),
            (EDUCATION_SURCHARGE_PAYABLE, row.education_surcharge_l1),
            (LOCAL_EDUCATION_SURCHARGE_PAYABLE, row.local_education_surcharge_l1),
        ]
        return derive_tax_debit_lines(
            "surcharge", declared, surcharge_components=components)
    if tax_type == "income_tax":
        return derive_tax_debit_lines("income_tax", declared)
    return []


# 申报状态并列建议与实际：建议值读计算建议 vat_payable_l1
@reads(VATDeclaration.vat_payable_l1)
def derive_tax_status(db: Session, account_id: int, tax_type: str, period: str) -> dict:
    """申报状态由「快照 + 归属缴款」派生，不建状态表。

    vat 并列建议与实际：declared_amount=缴款基准（实际优先），suggested_amount=计算建议
    vat_payable_l1（差额可见、不自动调平）；其他税种无双轨事实，suggested_amount=None。
    """
    snapshot_id, declared = declared_amount_for(db, account_id, tax_type, period)
    suggested = None
    if tax_type == "vat" and snapshot_id is not None:
        row = db.query(VATDeclaration).filter(active_version(VATDeclaration),
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == period,
        ).first()
        if row is not None:
            suggested = _d(row.vat_payable_l1).quantize(Q2, rounding=ROUND_HALF_UP)
    paid = tax_paid_amount(db, account_id, tax_type, period)
    if snapshot_id is None:
        status = "未申报"
        remaining = None
    elif declared is None:
        # 快照存在但官方应补事实缺项（income_tax 新口径未录入应补）：
        # 缴款基准未知 → 缺项待核，不拿 0 或系统值顶替（缺项不派已缴清/未缴）。
        status = "缺项待核"
        remaining = None
    else:
        paid_net = max(paid, Decimal("0"))
        remaining = (declared - paid_net).quantize(Q2, rounding=ROUND_HALF_UP)
        if remaining <= 0:
            status = "已缴清"
        else:
            status = "已申报未缴"

    # Recorded funds stay recorded, but a subsequent declaration cannot make
    # the older basis automatically current. Existing legacy payment registrations
    # lack an exact declaration-version pointer; report uncertainty instead of
    # marking them paid against a different revision.
    from services.tax_declaration_versions import DECLARATION_MODELS, active_declaration, declaration_payment_basis
    active = active_declaration(db, DECLARATION_MODELS[tax_type], account_id, period)
    basis_reason, version_evidence = declaration_payment_basis(db, account_id, tax_type, period, active)
    if basis_reason is not None:
        status = '申报版本待核'
        remaining = None

    unattributed = db.query(
        sqlfunc.count(models.Payment.id),
        sqlfunc.coalesce(sqlfunc.sum(models.Payment.amount_l1), 0),
    ).filter(
        models.Payment.account_id == account_id,
        models.Payment.payment_type == "tax",
        models.Payment.tax_type.is_(None),
    ).one()

    return {
        "tax_type": tax_type,
        "period": period,
        "status": status,
        "declared_amount": declared,
        "suggested_amount": suggested,
        "paid_amount": paid,
        "remaining_amount": remaining,
        "snapshot_id": snapshot_id,
        "basis_review_required": basis_reason is not None,
        "basis_review_reason": basis_reason,
        "payment_version_evidence": version_evidence,
        "debit_lines": (
            _tax_debit_lines(db, account_id, tax_type, period, declared)
            if snapshot_id is not None and declared is not None and basis_reason is None else []
        ),
        "unattributed_payment_count": int(unattributed[0] or 0),
        "unattributed_payment_amount": _d(unattributed[1]).quantize(Q2, rounding=ROUND_HALF_UP),
    }


# ── 企业所得税预缴申报表 (A类) ──

@reads(Invoice.amount_without_tax_l1)
@reads(TaxpayerTypeHistory.taxpayer_type_l3)
@reads(IncomeTaxDeclaration.declared_prepaid_cumulative_l1)
@reads(IncomeTaxDeclaration.tax_supplement_l1)
@reads(SaleItem.quantity_l1)
@reads(SaleItem.unit_cost_l2)
def generate_income_tax_prepayment(db: Session, account_id: int, year: int, quarter: int | None):
    """生成企业所得税预缴申报表（会计准则口径）

    quarter=None 表示年度属期（汇算清缴）：测算区间为 1月1日–12月31日，
    此前申报推定取同年全部季度申报；季度属期行为不变。
    """
    # BR-25：附加税减半唯一读点是 Account.surcharge_halved_l3。取不到账本就属于
    # 不可判定，必须报错，不得兜底造一张画像静默出数（身份/所得税/减半三项都会被猜）。
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

    # 确定属期日期范围（左闭右开，与 VAT 申报一致）；年度属期覆盖 1月1日–12月31日
    if quarter is None:
        start_date = datetime(year, 1, 1)
        end_date_exclusive = datetime(year + 1, 1, 1)
    else:
        start_date, end_date_exclusive = _quarter_range(year, quarter)
    end_date_str = (end_date_exclusive - timedelta(days=1)).strftime("%Y-%m-%d")

    # 会计准则口径：直接复用利润表，与 /api/income-tax-report 一致。
    from services.report_reads import income_tax_base
    from services.report_statements import read_income_statement
    is_data = read_income_statement(
        db, account_id,
        start_date.strftime("%Y-%m-%d"),
        end_date_str
    )

    operating_revenue, operating_cost, tax_and_surcharge, operating_expenses, gross_profit = (
        income_tax_base(is_data))

    # 实际利润额（简化，不考虑纳税调整）
    actual_profit = gross_profit

    # 使用 policy_engine 计算企业所得税；小微资格按申报属期口径取事实行
    # （年度申报→annual、季度预缴→prepayment），以 assessment 为唯一权威。
    identity = resolve_identity_for_period_by_account(
        db, account_id, start_date, end_date_exclusive - timedelta(days=1))
    profile = build_profile(
        account, start_date.date(), vat_type_override=identity["taxpayer_type_l3"],
        surcharge_halved_l3=account.surcharge_halved_l3)
    qualification = resolve_filing_qualification(db, account_id, year, quarter)
    tax_result = policy_income_tax(
        profile=profile,
        profit=actual_profit,
        ref_date=start_date.date(),
        qualification=qualification,
    )

    # 已预缴所得税额：按此前各期的实际申报事实推定（A200000 第30行口径），
    # 不得用账面 tax_income 计提数代替实际预缴（Issue #28 审核修正）。
    # 年度属期的推定窗口含 Q1–Q4 全部季度申报（YYYY 年度行字典序 < "YYYY-Q1"，天然排除）。
    prior_upper_exclusive = quarter_period(year, quarter) if quarter is not None else f"{year}-Q5"
    prepaid_tax = Decimal('0')
    prior_decls = db.query(IncomeTaxDeclaration).filter(active_version(IncomeTaxDeclaration),
        IncomeTaxDeclaration.account_id == account_id,
        IncomeTaxDeclaration.period >= quarter_period(year, 1),
        IncomeTaxDeclaration.period < prior_upper_exclusive,
    ).order_by(IncomeTaxDeclaration.period).all()
    if prior_decls:
        latest = prior_decls[-1]
        prepaid_tax = (_d(latest.declared_prepaid_cumulative_l1)
                       + _d(latest.tax_supplement_l1)).quantize(Q2, rounding=ROUND_HALF_UP)

    # 本期应补（退）所得税额（A200000 第32行 / A100000 第38行）：
    # 「累计实际应纳 − 本年累计已预缴」。本季实际应纳只反映当季，与累计已预缴
    # 直接相减跨季必出负数（GT-D11），因此按 1月1日 至本属期末的累计税基重算一次。
    if quarter is None:
        cumulative_actual_tax = tax_result.actual_tax
    else:
        cumulative_statement = read_income_statement(
            db, account_id, datetime(year, 1, 1).strftime("%Y-%m-%d"), end_date_str)
        cumulative_profit = cumulative_statement.get("gross_profit_total")
        if cumulative_profit is None:
            # 缺键折 0 会把「不知道累计利润」当成「利润为 0」，本期应补直接变负数，
            # 正是 GT-D11 要消灭的症状换了个触发条件（AP-7.3）。
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "income_statement.gross_profit_total",
                      "field_label": "累计利润总额（本期应补的计税依据）"},
            )
        cumulative_tax_result = policy_income_tax(
            profile=profile,
            profit=_d(cumulative_profit),
            ref_date=start_date.date(),
            qualification=qualification,
        )
        cumulative_actual_tax = cumulative_tax_result.actual_tax
    tax_supplement = (cumulative_actual_tax - prepaid_tax).quantize(
        Q2, rounding=ROUND_HALF_UP)

    return {
        "period": quarter_period(year, quarter) if quarter is not None else str(year),
        "year": year,
        "quarter": quarter,
        "period_start": start_date.strftime("%Y-%m-%d"),
        "period_end": end_date_str,
        "operating_revenue": operating_revenue.quantize(Q2, rounding=ROUND_HALF_UP),
        "operating_cost": operating_cost.quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_and_surcharge": tax_and_surcharge.quantize(Q2, rounding=ROUND_HALF_UP),
        "operating_expenses": operating_expenses.quantize(Q2, rounding=ROUND_HALF_UP),
        "gross_profit": gross_profit.quantize(Q2, rounding=ROUND_HALF_UP),
        "special_business_income": Decimal('0').quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_exempt_income": Decimal('0').quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_deduction_income": Decimal('0').quantize(Q2, rounding=ROUND_HALF_UP),
        "additional_deduction": Decimal('0').quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_reduction_income": Decimal('0').quantize(Q2, rounding=ROUND_HALF_UP),
        "actual_profit": tax_result.profit.quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_rate": tax_result.tax_rate,
        "income_type": tax_result.applied_income_type,
        # GT-D10：申报侧也要能说明「为什么不是 5%」，不只给 25% 的数字
        "small_micro_unconfirmed": tax_result.small_micro_unconfirmed,
        "small_micro_missing": tax_result.small_micro_missing,
        "reduction_item": tax_result.reduction_item,
        "tax_payable": tax_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP),
        "small_micro_discount": tax_result.reduction_amount.quantize(Q2, rounding=ROUND_HALF_UP),
        "actual_tax_payable": tax_result.actual_tax.quantize(Q2, rounding=ROUND_HALF_UP),
        # 累计口径的实际应纳：本期应补的另一端，供申报与核对回溯（GT-D11）。
        "cumulative_actual_tax_payable": cumulative_actual_tax.quantize(
            Q2, rounding=ROUND_HALF_UP),
        "special_business_prepaid": Decimal('0').quantize(Q2, rounding=ROUND_HALF_UP),
        "prepaid_tax": prepaid_tax.quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_supplement": tax_supplement,
    }


# ── 资产加速折旧明细表 (A201020) ──

@reads(FixedAsset.salvage_rate_l3)
@reads(FixedAsset.useful_life_l3)
@reads(FixedAsset.depreciation_method_l3)
@reads(FixedAsset.original_value_l1)
@reads(FixedAsset.start_date_l1)
@reads(FixedAssetDepreciation.accumulated_after_l2)
def generate_asset_depreciation_detail(db: Session, account_id: int, year: int, quarter: int):
    """生成资产加速折旧明细表"""
    # 确定季度日期范围（统一用 _quarter_range 左闭右开，与其他税务函数一致）
    start_date, end_date_exclusive = _quarter_range(year, quarter)
    end_date = end_date_exclusive - timedelta(days=1)

    # 固定资产明细
    assets = []
    total_original_value = Decimal('0')
    total_depreciation = Decimal('0')
    total_accumulated = Decimal('0')

    fixed_assets = db.query(models.FixedAsset).filter(
        models.FixedAsset.account_id == account_id,
        models.FixedAsset.status == "在用"
    ).all()

    for asset in fixed_assets:
        if asset.start_date_l1 and asset.start_date_l1 <= end_date.date():
            # 计算本期折旧（使用 AccountingEngine）
            months = (end_date.year - asset.start_date_l1.year) * 12 + (end_date.month - asset.start_date_l1.month)
            if 0 < months <= asset.useful_life_l3:
                result = _engine.calculate_depreciation_straight_line(
                    original_value=_d(asset.original_value_l1),
                    salvage_rate=_d(asset.salvage_rate_l3),
                    useful_life=asset.useful_life_l3,
                    months_used=months
                )
                period_depreciation = result.monthly_depreciation
                accumulated = result.accumulated_depreciation
            else:
                period_depreciation = Decimal('0')
                last_dep = db.query(sqlfunc.max(models.FixedAssetDepreciation.accumulated_after_l2)).filter(
                    models.FixedAssetDepreciation.asset_id == asset.id,
                    models.FixedAssetDepreciation.account_id == account_id
                ).scalar()
                accumulated = _d(last_dep) if last_dep else Decimal('0')

            assets.append({
                "name": asset.name,
                # 资产类别缺值时不许写「固定资产」这种中性值顶替（§2.9 新红线）：
                # 这一列会进 A201020 申报表明细，落库不是展示。
                "category": _require_asset_category(asset),
                "original_value": _d(asset.original_value_l1).quantize(Q2, rounding=ROUND_HALF_UP),
                "depreciation_method": asset.depreciation_method_l3,
                "useful_life": asset.useful_life_l3,
                "period_depreciation": period_depreciation.quantize(Q2, rounding=ROUND_HALF_UP),
                "accumulated_depreciation": accumulated.quantize(Q2, rounding=ROUND_HALF_UP)
            })

            total_original_value += _d(asset.original_value_l1)
            total_depreciation += period_depreciation
            total_accumulated += accumulated

    return {
        "year": year,
        "quarter": quarter,
        "account_id": account_id,
        "assets": assets,
        "total_original_value": total_original_value.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_depreciation": total_depreciation.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_accumulated": total_accumulated.quantize(Q2, rounding=ROUND_HALF_UP)
    }


# ── 声明快照存取（VATDeclaration / SurchargeDeclaration）──
# 由 routers/tax_declaration.py 下沉。全部为只读查询，强制 account_id 过滤。

def get_vat_declaration(db: Session, account_id: int, period: str):
    """按账本 + 属期取 VAT 声明快照，无则返回 None"""
    return db.query(VATDeclaration).filter(active_version(VATDeclaration),
        VATDeclaration.account_id == account_id,
        VATDeclaration.period == period,
    ).first()


def get_surcharge_declaration(db: Session, account_id: int, period: str):
    """按账本 + 属期取附加税声明，无则返回 None"""
    return db.query(SurchargeDeclaration).filter(active_version(SurchargeDeclaration),
        SurchargeDeclaration.account_id == account_id,
        SurchargeDeclaration.period == period,
    ).first()


def list_vat_declarations(db: Session, account_id: int):
    """按 id 倒序列出账本内全部 VAT 声明"""
    return db.query(VATDeclaration).filter(active_version(VATDeclaration),
        VATDeclaration.account_id == account_id,
    ).order_by(VATDeclaration.id.desc()).all()


def declarations_by_period(db: Session, account_id: int, periods: list) -> dict:
    """批量查询一组属期的声明状态，返回 {period: (vat_decl, sur_decl)}。

    替代循环内逐条 first() 的 N+1 查询（pending-declarations /
    declarations 列表场景）。属期在账本内唯一，每组取最早一条，
    与单条查询语义一致。
    """
    result = {p: (None, None) for p in periods}
    if not periods:
        return result
    for v in db.query(VATDeclaration).filter(active_version(VATDeclaration),
        VATDeclaration.account_id == account_id,
        VATDeclaration.period.in_(periods),
    ).order_by(VATDeclaration.id).all():
        if result[v.period][0] is None:
            result[v.period] = (v, result[v.period][1])
    for s in db.query(SurchargeDeclaration).filter(active_version(SurchargeDeclaration),
        SurchargeDeclaration.account_id == account_id,
        SurchargeDeclaration.period.in_(periods),
    ).order_by(SurchargeDeclaration.id).all():
        if result[s.period][1] is None:
            result[s.period] = (result[s.period][0], s)
    return result

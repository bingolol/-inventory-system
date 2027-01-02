# ⚠️ 注意：本路由当前仅包含只读操作（GET），不需要 uow 包裹。
# 如未来新增写操作（POST/PUT/DELETE）：单命令走 dispatch（自带事务），复合写入用 write_transaction 包裹。

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from datetime import date, datetime, timedelta

from database import get_db
from crud.invoice_linkage import invoice_edit_available
from schemas import TaxReport, TaxReportMonth, InvoiceOut, InvoiceDisplaySummary
from account_dep import get_account_id
from decimal import Decimal
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from utils.period import month_start, next_month_start, quarter_bounds
from errors import BusinessError, ErrorCode
from crud.finance import aggregate_vat_invoices
from crud.finance.tax_declarations import vat_segments
from policy.taxpayer_context import vat_filing_cycle_for_type
from enums import TaxpayerType, VatFilingCycle

router = APIRouter()


def _calculate_tax_data(db: Session, account_id: int, start_date: datetime, end_date: datetime):
    """汇总增值税属期数据（销项+进项抵扣）并计算应纳税额。

    发票汇总复用 crud.finance.aggregate_vat_invoices（单一真相源），
    与 compute_vat_declaration_facts 共用同一套进项抵扣逻辑，避免双轨漂移。
    日期边界：左闭右开 [start_date, end_date)。
    """
    from services.vat_periods import require_cycle_evidence
    require_cycle_evidence(db, account_id, start_date.date(), end_date.date())
    agg = aggregate_vat_invoices(db, account_id, start_date, end_date)
    account = agg["account"]
    profile = agg["profile"]

    # 使用 policy_engine 计算增值税（单一计算真相源）；按身份段各算各的税额后相加。
    tax_payable, carry_forward_l1, segments = vat_segments(db, account, agg)
    tax_payable_gross = Decimal("0")
    tax_reduction = Decimal("0")
    reduction_item = ""
    for _, segment_result in segments:
        tax_payable_gross += segment_result.tax_payable_gross
        tax_reduction += segment_result.tax_reduction
        reduction_item = segment_result.reduction_item

    cycles = {vat_filing_cycle_for_type(account, segment["profile"].vat_type)
              for segment, _ in segments}
    filing_cycle = next(iter(cycles)) if len(cycles) == 1 else "mixed"
    month_view = (next_month_start(start_date.date()) == end_date.date())
    note = "系统测算，不是正式申报或缴款凭据。"
    if month_view and VatFilingCycle.QUARTERLY in cycles:
        note = "含按季申报的交易：按完整申报季销售额判断起征点，本月只展示本月交易税额贡献。以对应季申报为准。"
    elif not month_view and profile.vat_type == TaxpayerType.SMALL_SCALE and filing_cycle == VatFilingCycle.MONTHLY:
        note = "按月申报：季度报表为逐月测算合计，不以季度销售额判断免税。"
    invoice_outs = []
    for invoice in agg["out_invoices"] + agg["in_invoices"]:
        invoice_out = InvoiceOut(
            id=invoice.id,
            can_edit=invoice_edit_available(db, invoice),
            is_reversed=invoice.is_reversed,
            invoice_no=invoice.invoice_no,
            direction=invoice.direction,
            invoice_type=invoice.invoice_type,
            tax_rate=invoice.tax_rate_l1,
            amount_without_tax=invoice.amount_without_tax_l1,
            tax_amount=invoice.tax_amount_l1,
            amount_with_tax=invoice.amount_with_tax_l1,
            counterparty_name=invoice.counterparty_name,
            seller_name=invoice.seller_name,
            buyer_name=invoice.buyer_name,
            issue_date=invoice.issue_date_l1,
            pdf_path=invoice.pdf_path,
            certification_status=invoice.certification_status_l3,
            certification_date=invoice.certification_date_l3,
            is_red_invoice=invoice.is_red_invoice,
            related_order_id=invoice.related_order_id,
            related_order_type=invoice.related_order_type,
            notes=invoice.notes,
            created_at=invoice.created_at
        )
        invoice_outs.append(invoice_out)

    return {
        "account": account,
        "profile": profile,
        "vat_filing_cycle": filing_cycle,
        "tax_payable_basis": note,
        "output_total": agg["output_total"].quantize(Q2, rounding=ROUND_HALF_UP),
        "output_tax_l1": agg["output_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
        "input_total": agg["input_total"].quantize(Q2, rounding=ROUND_HALF_UP),
        "input_tax_l1": agg["input_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_payable": tax_payable.quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_payable_gross": tax_payable_gross.quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_reduction": tax_reduction,
        "reduction_item": reduction_item,
        "carry_forward_l1": carry_forward_l1.quantize(Q2, rounding=ROUND_HALF_UP),
        "invoice_list": invoice_outs,
        "invoice_summary": InvoiceDisplaySummary(
            # 报表页「涉及发票」卡片的后端合计（#180）：与 invoice_list 同一批
            # 全量对象直接聚合，前端不得再 filter+reduce；销项不含税合计与
            # 申报表口径（output_total）同数
            out_count=len(agg["out_invoices"]),
            out_amount_without_tax=agg["output_total"].quantize(Q2, rounding=ROUND_HALF_UP),
            in_count=len(agg["in_invoices"]),
            in_amount_without_tax=sum(
                (_d(inv.amount_without_tax_l1) for inv in agg["in_invoices"]), Decimal("0")
            ).quantize(Q2, rounding=ROUND_HALF_UP),
        ),
        "period_start": start_date.strftime("%Y-%m-%d"),
        "period_end": (end_date - timedelta(days=1)).strftime("%Y-%m-%d"),
    }


@router.get("", response_model=TaxReport)
async def get_tax_report(
    year: int,
    quarter: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """获取增值税季度报表"""
    if quarter < 1 or quarter > 4:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "季度必须在 1-4 之间"})

    start_date, end_date = quarter_bounds(year, quarter)

    data = _calculate_tax_data(db, account_id, start_date, end_date)

    return TaxReport(
        year=year,
        quarter=quarter,
        period_start=data["period_start"],
        period_end=data["period_end"],
        taxpayer_type=data["profile"].vat_type,
        vat_filing_cycle=data["vat_filing_cycle"],
        tax_payable_basis=data["tax_payable_basis"],
        output_total=data["output_total"],
        output_tax_l1=data["output_tax_l1"],
        input_total=data["input_total"],
        input_tax_l1=data["input_tax_l1"],
        tax_payable=data["tax_payable"],
        invoice_list=data["invoice_list"],
        invoice_summary=data["invoice_summary"]
    )


@router.get("/monthly", response_model=TaxReportMonth)
async def get_tax_report_monthly(
    year: int,
    month: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """获取增值税月度报表"""
    if month < 1 or month > 12:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "月份必须在 1-12 之间"})

    # 月界由 utils/period 派生：next_month_start 统一处理 12 月跨年，不手写 year+1 分支；
    # 下游 aggregate_vat_invoices 按 datetime 消费（内部取 .date()），combine 回 datetime
    month_begin = month_start(date(year, month, 1))
    start_date = datetime.combine(month_begin, datetime.min.time())
    end_date = datetime.combine(next_month_start(month_begin), datetime.min.time())

    data = _calculate_tax_data(db, account_id, start_date, end_date)

    return TaxReportMonth(
        year=year,
        month=month,
        period_start=data["period_start"],
        period_end=data["period_end"],
        taxpayer_type=data["profile"].vat_type,
        vat_filing_cycle=data["vat_filing_cycle"],
        tax_payable_basis=data["tax_payable_basis"],
        output_total=data["output_total"],
        output_tax_l1=data["output_tax_l1"],
        input_total=data["input_total"],
        input_tax_l1=data["input_tax_l1"],
        tax_payable=data["tax_payable"],
        invoice_list=data["invoice_list"],
        invoice_summary=data["invoice_summary"]
    )

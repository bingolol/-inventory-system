from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from database import get_db
from account_dep import get_account_id
import crud, models

from datetime import datetime
from utils import end_of_day
from reports.definitions.balance_sheet import BALANCE_SHEET
from services.report_reads import require_ledger_for_reports
from services.report_statements import (
    StatementWindow, read_balance_sheet, read_definition, read_income_statement,
)
from enums import ReportSourceMode, REPORT_SOURCE_MODE_VALUES
from errors import legal_values_text

router = APIRouter()


@router.get("/balance-sheet")
def get_balance_sheet(
    date: str = Query(..., description="报表日期 (YYYY-MM-DD)"),
    trace: bool = Query(False, description="是否返回追溯链"),
    reconcile: bool = Query(False, description="是否返回双路径对账结果"),
    source_mode: str = Query(ReportSourceMode.INVOICE,
                             description="取数口径: " + legal_values_text(REPORT_SOURCE_MODE_VALUES)),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """生成资产负债表"""
    return read_balance_sheet(
        db, account_id, date, trace=trace, reconcile=reconcile, source_mode=source_mode)


@router.get("/income-statement")
def get_income_statement(
    start_date: str = Query(..., description="开始日期 (YYYY-MM-DD)"),
    end_date: str = Query(..., description="结束日期 (YYYY-MM-DD)"),
    trace: bool = Query(False, description="是否返回追溯链"),
    reconcile: bool = Query(False, description="是否返回双路径对账结果"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """生成利润表"""
    return read_income_statement(
        db, account_id, start_date, end_date, trace=trace, reconcile=reconcile)


@router.get("/financial-summary")
def get_financial_summary(
    date: str = Query(..., description="报表日期 (YYYY-MM-DD)"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """获取财务汇总信息"""
    require_ledger_for_reports(db, account_id)
    qd = end_of_day(datetime.strptime(date, "%Y-%m-%d"))
    balance_sheet = read_definition(
        db, account_id, BALANCE_SHEET, StatementWindow(bs_cutoff=qd))
    opening_balance = crud.get_latest_opening_balance(db, account_id, date)
    return {
        "balance_sheet": balance_sheet,
        "opening_balance_exists": opening_balance is not None,
        "opening_balance_date": opening_balance.date_l1.isoformat() if opening_balance else None
    }


@router.get("/cwbb-xqykjzz")
def get_cwbb_xqykjzz(
    report_type: str = Query(..., description="报表类型: monthly / quarterly / annual"),
    date: str = Query(..., description="报表日期 (YYYY-MM-DD)"),
    reconcile: bool = Query(False, description="请求同窗底层字段独立核对；不代替模板逐行预检"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """小企业会计准则财务报表（会小企01/02/03表）模板数据聚合接口"""
    from schemas.financial_report import parse_report_selection
    selection = parse_report_selection({'report_type': report_type, 'date': date})
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    report = crud.generate_cwbb_xqykjzz(
        db, account_id, selection.report_type, selection.date.isoformat(), account,
        include_reconciliation=reconcile)
    return report

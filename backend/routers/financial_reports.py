from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from database import get_db
from account_dep import get_account_id
import crud, models

from datetime import datetime
from utils import end_of_day, to_decimal
from utils.price import MONEY_TOLERANCE
from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from reports.reconcile import ReportReconciliation, values_for_reconcile
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.income_statement import INCOME_STATEMENT
from services.report_reads import require_report_field, require_ledger_for_reports
from enums import ReportSourceMode, REPORT_SOURCE_MODE_VALUES
from errors import BusinessError, ErrorCode, legal_values_text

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
    if source_mode not in REPORT_SOURCE_MODE_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "取数口径只能是：" + legal_values_text(REPORT_SOURCE_MODE_VALUES)},
        )
    require_ledger_for_reports(db, account_id)
    qd = end_of_day(datetime.strptime(date, "%Y-%m-%d"))
    sn = LedgerSnapshot(db, account_id, bs_cutoff=qd)
    engine = ReportEngine()
    result = engine.execute(BALANCE_SHEET, sn, trace=trace, source_mode=source_mode)
    # 平衡读数的两个金额键缺键即抛 TRUTH_SOURCE_FIELD_MISSING，不折 0——
    # 折 0 会让界面拿到 balanced=True 的假结论。
    ta_raw = require_report_field(result, "total_assets", "资产负债表资产总计")
    tle_raw = require_report_field(result, "total_liabilities_and_equity", "资产负债表负债与权益合计")
    # trace 与 BOTH 口径下引擎返回 {"value": ...} 嵌套读数，其余口径返回标量。
    nested_readings = trace or source_mode == ReportSourceMode.BOTH
    ta = ta_raw["value"] if nested_readings else ta_raw
    tle = tle_raw["value"] if nested_readings else tle_raw
    # @verifies: 资产 对 负债+权益的平衡读数（balanced 标志的来源）。差值只用于判
    # 是否平衡，不派生新金额；该校验留在读侧，不下沉引擎（引擎自证输入）。
    result["balanced"] = abs(to_decimal(ta) - to_decimal(tle)) < MONEY_TOLERANCE
    if reconcile:
        # 对账恒按 invoice 口径取值，不让请求口径漂进对账载荷。
        recon_values = values_for_reconcile(result, BALANCE_SHEET)
        if source_mode != ReportSourceMode.INVOICE:
            recon_values = values_for_reconcile(
                engine.execute(BALANCE_SHEET, sn, source_mode=ReportSourceMode.INVOICE), BALANCE_SHEET)
        recon = ReportReconciliation(db, sn, report_type="balance_sheet")
        result["_reconciliation"] = recon.reconcile(
            BALANCE_SHEET, recon_values, source_mode=ReportSourceMode.INVOICE).to_dict()
    return result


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
    require_ledger_for_reports(db, account_id)
    sd = datetime.strptime(start_date, "%Y-%m-%d")
    ed = end_of_day(datetime.strptime(end_date, "%Y-%m-%d"))
    sn = LedgerSnapshot(db, account_id, bs_cutoff=ed, period_start=sd, period_end=ed)
    engine = ReportEngine()
    result = engine.execute(INCOME_STATEMENT, sn, trace=trace)
    if reconcile:
        recon_values = values_for_reconcile(result, INCOME_STATEMENT)
        recon = ReportReconciliation(db, sn, report_type="income_statement")
        result["_reconciliation"] = recon.reconcile(INCOME_STATEMENT, recon_values).to_dict()
    return result


@router.get("/financial-summary")
def get_financial_summary(
    date: str = Query(..., description="报表日期 (YYYY-MM-DD)"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """获取财务汇总信息"""
    require_ledger_for_reports(db, account_id)
    qd = end_of_day(datetime.strptime(date, "%Y-%m-%d"))
    sn = LedgerSnapshot(db, account_id, bs_cutoff=qd)
    engine = ReportEngine()
    balance_sheet = engine.execute(BALANCE_SHEET, sn)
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
    reconcile: bool = Query(False, description="是否附底稿与 DSL 的逐行对账载荷（只读第二意见，不改底稿数值）"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """小企业会计准则财务报表（会小企01/02/03表）模板数据聚合接口"""
    from schemas.financial_report import parse_report_selection
    selection = parse_report_selection({'report_type': report_type, 'date': date})
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    report = crud.generate_cwbb_xqykjzz(db, account_id, selection.report_type, selection.date.isoformat(), account)
    if reconcile:
        # 第三条对账 side：底稿行 vs DSL 字段逐行比对。只追加 _reconciliation 键，
        # 底稿数值、既有响应键与导出模板一律不变（比对是只读的第二意见）。
        from reports.reconcile import reconcile_cwbb_draft
        report["_reconciliation"] = reconcile_cwbb_draft(db, account_id, report, selection.report_type)
    return report

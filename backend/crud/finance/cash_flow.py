"""现金流量表"""

from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy.orm import Session

import models
from enums import FlowCategory
from utils import _d, Q2, end_of_day
from utils.price import ROUND_HALF_UP
from lineage import reads

from ._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from reports.definitions.balance_sheet import BALANCE_SHEET
from .cash_flow_classifier import (
    classify_bank_transaction,
    classify_cash_flow_transaction,
    classify_confirmed_cash_flow,
    CF_LINE_MAP,
)
from account_codes import BANK_DEPOSITS, FINANCIAL_EXPENSES
from operation_result import EntityType
from source_ref import SourceRef
from models import BankTransaction, CashFlowTransaction, OpeningBalance

@reads(CashFlowTransaction.flow_category_l2)
def list_cash_flow_transactions(db: Session, account_id: int, skip: int = 0, limit: int = 100,
                                 start_date: "str | datetime" = None, end_date: "str | datetime" = None,
                                 flow_category: str = None):
    q = db.query(models.CashFlowTransaction).filter(models.CashFlowTransaction.account_id == account_id)
    # DateRange 依赖已解析成 datetime；字符串入参只在直接调用时出现
    if start_date:
        start_dt = start_date if isinstance(start_date, datetime) else datetime.strptime(start_date, "%Y-%m-%d")
        q = q.filter(models.CashFlowTransaction.transaction_date_l1 >= start_dt)
    if end_date:
        end_dt = end_date if isinstance(end_date, datetime) else end_of_day(datetime.strptime(end_date, "%Y-%m-%d"))
        q = q.filter(models.CashFlowTransaction.transaction_date_l1 <= end_dt)
    if flow_category:
        q = q.filter(models.CashFlowTransaction.flow_category_l2 == flow_category)
    total = q.count()
    items = q.order_by(models.CashFlowTransaction.transaction_date_l1.desc()).offset(skip).limit(limit).all()
    return total, items


@reads(OpeningBalance.cash_balance_l1)
@reads(OpeningBalance.bank_balance_l1)
@reads(CashFlowTransaction.amount_l1)
@reads(BankTransaction.amount_l1)
def generate_cash_flow_statement(db: Session, account_id: int, start_date: str, end_date: str):
    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1) - timedelta(seconds=1)

    sn = LedgerSnapshot(db, account_id, period_start=start_dt, period_end=end_dt)

    # 期初滚入期间开始前的业务；开始当天正式期初凭证仍属于期初余额。
    engine = ReportEngine()
    beginning = LedgerSnapshot(db, account_id, bs_cutoff=start_dt, opening_at=start_dt)
    ending = LedgerSnapshot(db, account_id, bs_cutoff=end_dt)
    beginning_cash_balance = _d(engine.execute(BALANCE_SHEET, beginning)['monetary_funds'])
    independent_ending_cash = _d(engine.execute(BALANCE_SHEET, ending)['monetary_funds'])

    # 初始化 CF01~CF19 明细金额（收为正，付为负）
    cf_items = {code: Decimal("0") for code in CF_LINE_MAP.keys()}
    classification_issues = []
    sources = {code: [] for code in CF_LINE_MAP}

    # 手动录入的现金流水
    for tx in sn.cash_flow_transactions():
        code = classify_confirmed_cash_flow(sn, tx)
        cash_ref = SourceRef.document(EntityType.CASH_FLOW, tx.id)
        if code is None:
            classification_issues.append(cash_ref.to_dict(amount=str(tx.amount_l1)))
            code = classify_cash_flow_transaction(tx)
        sign = Decimal("1") if tx.type == "inflow" else Decimal("-1")
        cf_items[code] += sign * _d(tx.amount_l1)
        sources[code].append(cash_ref.to_dict())

    # 从银行流水表读取数据
    for tx in sn.bank_transactions():
        code = classify_bank_transaction(db, tx, confirmed_only=True)
        bank_ref = SourceRef.document(EntityType.BANK_ENTRY, tx.id)
        if code is None and sn.source_account_codes(EntityType.BANK_ENTRY.value, tx.id) == {BANK_DEPOSITS, FINANCIAL_EXPENSES}:
            code = 'CF02' if tx.transaction_type == 'inflow' else 'CF06'
        if code is None:
            classification_issues.append(bank_ref.to_dict(amount=str(tx.amount_l1)))
            code = classify_bank_transaction(db, tx)
        sign = Decimal("1") if tx.transaction_type == "inflow" else Decimal("-1")
        cf_items[code] += sign * _d(tx.amount_l1)
        sources[code].append(bank_ref.to_dict())

    # 按大类汇总
    operating_inflows = cf_items.get("CF01", Decimal("0")) + cf_items.get("CF02", Decimal("0"))
    operating_outflows = -(cf_items.get("CF03", Decimal("0")) + cf_items.get("CF04", Decimal("0"))
                          + cf_items.get("CF05", Decimal("0")) + cf_items.get("CF06", Decimal("0")))
    investing_inflows = cf_items.get("CF08", Decimal("0")) + cf_items.get("CF09", Decimal("0")) + cf_items.get("CF10", Decimal("0"))
    investing_outflows = -(cf_items.get("CF11", Decimal("0")) + cf_items.get("CF12", Decimal("0")))
    financing_inflows = cf_items.get("CF14", Decimal("0")) + cf_items.get("CF15", Decimal("0"))
    financing_outflows = -(cf_items.get("CF16", Decimal("0")) + cf_items.get("CF17", Decimal("0")) + cf_items.get("CF18", Decimal("0")))

    net_operating = operating_inflows - operating_outflows
    net_investing = investing_inflows - investing_outflows
    net_financing = financing_inflows - financing_outflows
    net_cash_flow = net_operating + net_investing + net_financing
    ending_cash_balance = beginning_cash_balance + net_cash_flow

    # 注：原此处有"期末余额 vs 期初+净流量"和"净流量 vs 三类合计"两处校验，
    # 但校验两边用的是同一批变量做同公式计算，恒等永不失败，属虚假安全感，已移除。
    # 现金流真校验应由独立路径（如总账 1001/1002 余额 vs 期末现金余额）实现，
    # 见 reconcile.py 的双路径对账机制。

    cf_details = {code: amount.quantize(Q2, rounding=ROUND_HALF_UP) for code, amount in cf_items.items()}

    return {
        "period": f"{start_date} 至 {end_date}",
        "operating_activities": {
            "inflows": operating_inflows.quantize(Q2, rounding=ROUND_HALF_UP),
            "outflows": operating_outflows.quantize(Q2, rounding=ROUND_HALF_UP),
            "net": net_operating.quantize(Q2, rounding=ROUND_HALF_UP)
        },
        "investing_activities": {
            "inflows": investing_inflows.quantize(Q2, rounding=ROUND_HALF_UP),
            "outflows": investing_outflows.quantize(Q2, rounding=ROUND_HALF_UP),
            "net": net_investing.quantize(Q2, rounding=ROUND_HALF_UP)
        },
        "financing_activities": {
            "inflows": financing_inflows.quantize(Q2, rounding=ROUND_HALF_UP),
            "outflows": financing_outflows.quantize(Q2, rounding=ROUND_HALF_UP),
            "net": net_financing.quantize(Q2, rounding=ROUND_HALF_UP)
        },
        "net_cash_flow": net_cash_flow.quantize(Q2, rounding=ROUND_HALF_UP),
        "beginning_cash_balance": beginning_cash_balance.quantize(Q2, rounding=ROUND_HALF_UP),
        "ending_cash_balance": ending_cash_balance.quantize(Q2, rounding=ROUND_HALF_UP),
        'cash_balance_diff': (ending_cash_balance - independent_ending_cash).quantize(Q2, rounding=ROUND_HALF_UP),
        'classification_issues': classification_issues,
        'detail_sources': sources,
        "cf_details": cf_details,
    }

"""现金流量流水查询。

现金流量表的金额与可信度结构已收口到 `services.report_statements.read_cash_flow_statement`
（DSL + `reports.cash_flow_credibility`），本模块只保留流水列表查询。
"""

from datetime import datetime

from sqlalchemy.orm import Session

import models
from lineage import reads
from models import CashFlowTransaction
from utils import end_of_day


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
    items = q.order_by(models.CashFlowTransaction.transaction_date_l1.desc(), models.CashFlowTransaction.id.desc()).offset(skip).limit(limit).all()
    return total, items

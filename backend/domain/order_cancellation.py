"""取消规划所需的原单事实；不是可执行命令。"""
from dataclasses import dataclass
from datetime import datetime


@dataclass
class OrderCancellationIntent:
    account_id: int
    operator: str
    order_type: str
    order_id: int
    cash_handling: str | None = None
    reversal_date: datetime | None = None
    red_invoice_id: int | None = None
    approval_summary: str = ""

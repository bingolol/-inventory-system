from decimal import Decimal
from datetime import datetime
from typing import Optional, Type, Any
from sqlalchemy.orm import Session
from sqlalchemy import ColumnElement
import re
import unicodedata

from errors import BusinessError, ErrorCode

Q2 = Decimal('0.01')
ZERO = Decimal('0')

_WHITESPACE = re.compile(r"[\s\u3000]+")


def normalize_business_key(value: Optional[str]) -> str:
    """业务唯一键归一化：NFKC（全角转半角）+ 去所有空白 + 转大写。

    SKU/税号/发票代码与号码等「同一业务键的不同写法」必须先归一化再比对，
    否则唯一索引只能挡住逐字相同的重复。
    """
    if value is None:
        return ""
    return _WHITESPACE.sub("", unicodedata.normalize("NFKC", str(value))).upper()



def to_decimal(val):
    """安全转换为 Decimal，None → 0"""
    if val is None:
        return Decimal('0')
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


_d = to_decimal  # 历史别名，新代码请用 to_decimal


def end_of_day(dt: datetime) -> datetime:
    """返回当日 23:59:59，用于截止时间查询"""
    return dt.replace(hour=23, minute=59, second=59, microsecond=0)


# ── 实体查询 ──

# (错误码, 消息模板预设参数, ID 参数名) —— ID 参数名必须与错误码模板占位符一致，
# 否则 BusinessError 回退整段模板，用户看到 {xxx} 字面量
ENTITY_ERROR_CODES = {
    "SaleOrder": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "销售单"}, "order_id"),
    "PurchaseOrder": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "采购单"}, "order_id"),
    "Expense": (ErrorCode.EXPENSE_NOT_FOUND, {}, "expense_id"),
    "FixedAsset": (ErrorCode.FIXED_ASSET_NOT_FOUND, {}, "asset_id"),
    "IntangibleAsset": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "无形资产"}, "order_id"),
    "Product": (ErrorCode.PRODUCT_NOT_FOUND, {}, "product_id"),
    "Customer": (ErrorCode.CUSTOMER_NOT_FOUND, {}, "customer_id"),
    "Supplier": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "供应商"}, "order_id"),
    "Invoice": (ErrorCode.INVOICE_NOT_FOUND, {}, "id"),
    "PersonalTransaction": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "个人流水记录"}, "order_id"),
    "PersonalAdvance": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "垫付单"}, "order_id"),
    "PersonalAdvanceRepayment": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "偿还记录"}, "order_id"),
    "CashFlowTransaction": (ErrorCode.CASH_FLOW_NOT_FOUND, {}, "transaction_id"),
    "BankStatement": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "对账单"}, "order_id"),
    "OpeningBalance": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "期初余额"}, "order_id"),
    "Payment": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "付款记录"}, "order_id"),
    "Receipt": (ErrorCode.ORDER_NOT_FOUND, {"order_type": "收款记录"}, "order_id"),
}

_DEFAULT_ENTITY_ERROR = (ErrorCode.ORDER_NOT_FOUND, {}, "order_id")


def get_or_404(db: Session, model: Type, id: int, account_id: int,
               extra_filters: Optional[list] = None) -> Any:
    """查询实体，不存在则抛 BusinessError (404)"""
    q = db.query(model).filter(
        model.id == id,
        model.account_id == account_id,
    )
    model_name = model.__name__
    if hasattr(model, 'is_deleted'):
        q = q.filter(model.is_deleted == False)
    if extra_filters:
        for f in extra_filters:
            q = q.filter(f)
    obj = q.first()
    if not obj:
        error_code, error_data, id_key = ENTITY_ERROR_CODES.get(
            model_name, _DEFAULT_ENTITY_ERROR
        )
        raise BusinessError(code=error_code, data={**error_data, id_key: id})
    return obj


# ── 日期操作 ──

DATE_FMT = "%Y-%m-%d"


def parse_date(s: str) -> datetime:
    """解析 'YYYY-MM-DD' → datetime"""
    return datetime.strptime(s, DATE_FMT)




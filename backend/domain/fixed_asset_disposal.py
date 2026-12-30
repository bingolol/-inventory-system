"""固定资产处置的显式事实输入：未到账不得按银行到账入账。"""
from datetime import date
from decimal import Decimal, InvalidOperation

from errors import BusinessError, ErrorCode
from utils.price import quantize


def parse_disposal_date(value) -> date:
    if value is None or value == "":
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "处置日期不能为空，请提供业务发生日期"})
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        except ValueError:
            pass
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                        data={"details": "处置日期必须是实际业务日期 YYYY-MM-DD"})


def validate_disposal_funding(price, bank_account_id) -> Decimal:
    if price is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "disposal_price", "field_label": "固定资产处置价格（无偿处置请显式传 0）"})
    try:
        amount = Decimal(str(price))
        valid = amount.is_finite() and amount >= 0 and quantize(amount) == amount
    except (InvalidOperation, ValueError):
        valid = False
    if not valid:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "固定资产处置价格必须是非负的实际金额，精确到分"})
    if amount > 0 and bank_account_id is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "bank_account_id", "field_label": "处置款实际到账的本账套银行账户（尚未到账不能通过此入口登记）"})
    if bank_account_id is not None and (type(bank_account_id) is not int or bank_account_id <= 0):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "请选择处置款实际到账的本账套银行账户"})
    return amount

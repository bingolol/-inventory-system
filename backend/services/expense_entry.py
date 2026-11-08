"""费用录入的唯一业务校验入口。

HTTP 路由与 MCP 工具都在这里取同一套判据，两条通道不各自实现：

- 缺值不补默认值（§2.9）：缺字段抛 TRUTH_SOURCE_FIELD_MISSING；
- 显式零金额走「金额必须大于 0」的业务拒绝，与「缺金额」区分开（0 是金额值不是空值）；
- 类别、功能分类必须是 `backend/enums.py` 的合法值；
- 业务日期所在期间已月结一律拒绝，判据只取 `services.accounting_periods.is_period_closed`；
- 个人垫付必须给实际垫付人与垫付日期，且费用日期须与垫付日期同日。

dry_run 预演同样调用本模块：预演通过只说明当前输入能过校验，不承诺正式执行一定成功，
正式执行仍会完整走一遍。
"""
from typing import Any, Optional

from errors import BusinessError, ErrorCode, legal_values_text
from enums import EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES
from schemas.expense import ExpenseCreate
from services.accounting_periods import is_period_closed, period_label

# 字段键 → 用户可读名称；缺值报错与 422 文案共用，不另抄一份
EXPENSE_FIELD_LABELS = {
    "category": "费用类别",
    "functional_category": "费用功能分类",
    "amount": "金额",
    "expense_date": "费用日期",
    "payment_method": "付款方式",
}

REQUIRED_EXPENSE_FIELDS = ("category", "functional_category", "amount",
                           "expense_date", "payment_method")


def missing_field(field: str) -> BusinessError:
    """缺值统一出口：明确拒绝并点名缺的是哪个字段。"""
    return BusinessError(
        code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
        data={"field": field, "field_label": EXPENSE_FIELD_LABELS[field]},
    )


def build_expense(payload: dict) -> ExpenseCreate:
    """把外部参数转成费用输入模型：先判缺值，再判类型与合法值。

    MCP 与 HTTP 走同一份模型；MCP 侧只是多一层「dict → 模型」的转换，
    转换失败也要说清是缺值还是非法值。付款状态不是调用方输入，
    由付款方式这一业务事实派生（垫付即已付，公司应付即未付）。
    """
    for field in REQUIRED_EXPENSE_FIELDS:
        value = payload.get(field)
        if value is None or value == "":
            raise missing_field(field)

    amount = payload.get("amount")
    if isinstance(amount, bool) or amount is None:
        raise missing_field("amount")

    payload = dict(payload)
    payload["payment_status"] = ("paid" if payload.get("payment_method") == "private_advance"
                                 else "unpaid")

    try:
        return ExpenseCreate(**payload)
    except ValueError as exc:
        raise _translate_model_error(exc, payload) from None


def _translate_model_error(exc: ValueError, payload: dict) -> BusinessError:
    """模型校验失败 → 具名业务错误，不让 pydantic 的英文原文漏给用户。"""
    text = str(exc)
    if "category" in payload and payload.get("category") not in EXPENSE_CATEGORIES:
        return BusinessError(
            code=ErrorCode.EXPENSE_CATEGORY_INVALID,
            action_data={"options": list(EXPENSE_CATEGORIES)},
            data={"category": payload.get("category"),
                  "valid_values_text": legal_values_text(EXPENSE_CATEGORIES)},
        )
    if (payload.get("functional_category") is not None
            and payload.get("functional_category") not in EXPENSE_FUNCTIONAL_CATEGORIES):
        return BusinessError(
            code=ErrorCode.EXPENSE_FUNCTIONAL_CATEGORY_INVALID,
            action_data={"options": list(EXPENSE_FUNCTIONAL_CATEGORIES)},
            data={"functional_category": payload.get("functional_category"),
                  "valid_values": EXPENSE_FUNCTIONAL_CATEGORIES,
                  "valid_values_text": legal_values_text(EXPENSE_FUNCTIONAL_CATEGORIES)},
        )
    if "amount" in payload:
        return BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"金额必须大于 0，收到：{payload.get('amount')}"},
            ai_instruction="STOP_RETRYING. 金额是用户明确给出的业务事实；缺失时先问用户，不要填 0 或补估算值。",
        )
    return BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": text})


def validate_expense_entry(db: Any, account_id: int,
                           expense: ExpenseCreate) -> None:
    """费用入账前的全部业务校验（两个入口共用，写库之前执行）。"""
    if expense.category not in EXPENSE_CATEGORIES:
        raise BusinessError(
            code=ErrorCode.EXPENSE_CATEGORY_INVALID,
            action_data={"options": list(EXPENSE_CATEGORIES)},
            data={"category": expense.category,
                  "valid_values_text": legal_values_text(EXPENSE_CATEGORIES)},
        )

    if (expense.functional_category
            and expense.functional_category not in EXPENSE_FUNCTIONAL_CATEGORIES):
        raise BusinessError(
            code=ErrorCode.EXPENSE_FUNCTIONAL_CATEGORY_INVALID,
            action_data={"options": list(EXPENSE_FUNCTIONAL_CATEGORIES)},
            data={"functional_category": expense.functional_category,
                  "valid_values": EXPENSE_FUNCTIONAL_CATEGORIES,
                  "valid_values_text": legal_values_text(EXPENSE_FUNCTIONAL_CATEGORIES)},
        )

    if expense.amount is None or expense.amount <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"金额必须大于 0，收到：{expense.amount}"},
            ai_instruction="STOP_RETRYING. 金额是用户明确给出的业务事实；缺失时先问用户，不要填 0 或补估算值。",
        )

    if expense.expense_date is None:
        raise missing_field("expense_date")

    if is_period_closed(db, account_id, expense.expense_date):
        raise BusinessError(
            code=ErrorCode.PERIOD_CLOSED,
            data={"period": period_label(expense.expense_date),
                  "action": "补录费用"},
        )

    private_advance = expense.payment_method == "private_advance"
    if private_advance and (not (expense.advancer_name or "").strip()
                            or expense.advance_date is None):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付费用须填写实际垫付人及垫付日期"},
            ai_instruction="STOP_RETRYING. 请确认垫付人和实际垫付日期，不得猜测。")
    if private_advance and expense.advance_date != expense.expense_date.date():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "费用日期与垫付日期不同，请先登记公司应付费用，再按实际日期登记个人垫付款"},
            ai_instruction="STOP_RETRYING. 请分开登记费用和付款，分别使用真实发生日期。")


def resolve_payment_status(expense: ExpenseCreate) -> str:
    """新建费用的付款状态由业务事实决定，不由调用方传入。"""
    return "paid" if expense.payment_method == "private_advance" else "unpaid"

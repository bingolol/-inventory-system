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
from typing import Any

from errors import BusinessError, ErrorCode, legal_values_text
from enums import (EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES,
                   PAYMENT_METHOD_VALUES)
from schemas.expense import ExpenseCreate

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
    """把外部参数转成费用输入模型：先判缺值，再判合法值，最后判类型。

    HTTP 与 MCP 都走这里：HTTP 侧由路由把请求体显式转成本函数的入参，
    MCP 侧直接把工具参数传进来。两条通道因此得到同一套缺值/合法值判据
    与同一组错误码——这是「同一笔业务两个入口同一结果」的落点。
    付款状态不是调用方输入，由付款方式这一业务事实派生。
    """
    for field in REQUIRED_EXPENSE_FIELDS:
        value = payload.get(field)
        if value is None or value == "":
            raise missing_field(field)

    amount = payload.get("amount")
    if isinstance(amount, bool) or amount is None:
        raise missing_field("amount")

    # 合法值必须先于模型校验判：模型不写死枚举（否则非法值会变成 pydantic 的
    # 422 VALIDATION_ERROR，与 MCP 的业务错误码不一致）。
    _reject_illegal_values(payload)

    try:
        return ExpenseCreate(**payload)
    except BusinessError as exc:
        details = exc.data.get("details", "") if isinstance(exc.data, dict) else ""
        if exc.code == ErrorCode.VALIDATION_ERROR and "业务日期" in details:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"field": "expense_date",
                      "details": f"费用日期无法解析，需要 YYYY-MM-DD：{payload.get('expense_date')}"},
                ai_instruction=("STOP_RETRYING. 请按原凭据核对日期，用 YYYY-MM-DD 公历日期；"
                                "不要把数字当时间戳，也不要猜成今天。"),
            ) from None
        raise
    except ValueError as exc:
        raise _translate_model_error(exc, payload) from None


def build_expense_update(payload: dict):
    """费用更新入参 → 更新模型：进凭证的字段在参数校验阶段就拒绝。

    与 `build_expense` 同属契约层，HTTP 与 MCP 都从这里进。拒绝发生在查库之前、
    任何写操作之前——调用方在「操作之前」就拿到明确指引，不必等业务走到一半。
    """
    from schemas.expense import EXPENSE_ACCOUNTING_FIELDS, ExpenseUpdate

    blocked = [field for field in EXPENSE_ACCOUNTING_FIELDS if field in payload]
    if blocked:
        labels = [EXPENSE_ACCOUNTING_FIELDS[field] for field in blocked]
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"这些字段已进总账凭证，不能直接修改：{'、'.join(labels)}",
                  "fields": blocked,
                  "correct_action": "reverse_then_recreate"},
            ai_instruction=(
                "STOP_RETRYING. 凭证不可变：改金额/类别/功能分类/业务日期/付款方式，"
                "必须「冲红原费用 + 按正确值重新登记」。先向用户复述原单并确认冲红，"
                "不要用更新接口改这些字段。"),
        )

    unknown = [field for field in payload if field not in ExpenseUpdate.model_fields]
    if unknown:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"不支持的字段：{'、'.join(unknown)}",
                  "fields": unknown,
                  "supported": sorted(ExpenseUpdate.model_fields)},
            ai_instruction="STOP_RETRYING. 只允许改说明与图片；其它字段不支持更新。",
        )

    try:
        return ExpenseUpdate(**payload)
    except ValueError as exc:
        raise _translate_model_error(exc, payload) from None


def _reject_illegal_values(payload: dict) -> None:
    """币种、类别、功能分类、付款方式的合法值判定（所有入口共用的唯一一处）。

    付款方式必须一起判：它决定贷方走 2202 应付账款还是 2241 其他应付款，
    非法值不拦会直接记错科目，而且 `payment_status` 也会跟着派生错。

    币种也在这里判而不是留给模型：模型 validator 抛的 ValueError 会被翻成
    泛化的「字段校验未通过」，把「多币种暂未实现」这句原话丢掉；先在这里判
    才能给出具名原因，也才与「先判合法值、后判类型」的次序一致。
    """
    currency = payload.get("currency")
    if currency and str(currency).upper() != "CNY":
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"多币种暂未实现，只支持 CNY，收到：{currency}",
                  "currency": currency,
                  "supported": ["CNY"]},
            ai_instruction="STOP_RETRYING. 多币种未实现；不要改币种字段绕过，先向用户确认记账币种。",
        )
    category = payload.get("category")
    if category not in EXPENSE_CATEGORIES:
        raise BusinessError(
            code=ErrorCode.EXPENSE_CATEGORY_INVALID,
            action_data={"options": list(EXPENSE_CATEGORIES)},
            data={"category": category,
                  "valid_values_text": legal_values_text(EXPENSE_CATEGORIES)},
        )
    functional = payload.get("functional_category")
    if functional is not None and functional not in EXPENSE_FUNCTIONAL_CATEGORIES:
        raise BusinessError(
            code=ErrorCode.EXPENSE_FUNCTIONAL_CATEGORY_INVALID,
            action_data={"options": list(EXPENSE_FUNCTIONAL_CATEGORIES)},
            data={"functional_category": functional,
                  "valid_values": EXPENSE_FUNCTIONAL_CATEGORIES,
                  "valid_values_text": legal_values_text(EXPENSE_FUNCTIONAL_CATEGORIES)},
        )
    payment_method = payload.get("payment_method")
    if payment_method is not None and payment_method not in PAYMENT_METHOD_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            action_data={"options": list(PAYMENT_METHOD_VALUES)},
            data={"details": f"付款方式不合法，合法值：{legal_values_text(PAYMENT_METHOD_VALUES)}，收到：{payment_method}",
                  "payment_method": payment_method,
                  "valid_values": list(PAYMENT_METHOD_VALUES)},
            ai_instruction="STOP_RETRYING. 付款方式决定贷方科目，不能猜；请向用户确认是公司付款还是个人垫付。",
        )


def _translate_model_error(exc: ValueError, payload: dict) -> BusinessError:
    """模型校验失败 → 具名业务错误，不让 pydantic 的英文原文漏给用户。

    先看模型究竟报的是哪个字段、哪类约束，再决定文案；不能因为 payload 里有
    amount 就把任何失败都说成「金额必须大于 0」——100.005 确实大于 0，那样报
    用户按提示改金额永远改不好。
    """
    problems = _field_problems(exc)
    # 类别、功能分类、付款方式的非法值在 _reject_illegal_values 已拦下，这里不会再出现
    if "amount" in problems:
        if problems["amount"] & {"decimal_max_places", "decimal_max_digits"}:
            return BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"金额最多两位小数，收到：{payload.get('amount')}"},
            )
        if problems["amount"] & {"decimal_parsing", "decimal_type", "int_parsing",
                                 "float_parsing", "int_type", "float_type"}:
            return BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"金额不是有效数字：{payload.get('amount')}"},
                ai_instruction="STOP_RETRYING. 金额是用户明确给出的业务事实；不是数字时先问用户，不要自行换算。",
            )
        return BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"金额必须大于 0，收到：{payload.get('amount')}"},
            ai_instruction="STOP_RETRYING. 金额是用户明确给出的业务事实；缺失时先问用户，不要填 0 或补估算值。",
        )
    if "expense_date" in problems:
        return BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用日期无法解析，需要 YYYY-MM-DD：{payload.get('expense_date')}"},
        )
    if "advance_date" in problems:
        return BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付日期无法解析，需要 YYYY-MM-DD：{payload.get('advance_date')}"},
        )
    if "advancer_name" in problems:
        return BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付人姓名过长（最多 100 字）：{payload.get('advancer_name')}"},
        )
    if "currency" in problems:
        return BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"币种只支持 CNY，收到：{payload.get('currency')}"},
            ai_instruction="STOP_RETRYING. 多币种未实现；不要改币种字段绕过，先向用户确认记账币种。",
        )
    # 兜底也要说人话：pydantic 的英文原文不进用户可见消息
    return BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"字段校验未通过：{_plain_fields(problems)}",
              "fields": sorted(problems)},
        ai_instruction="STOP_RETRYING. 按字段名核对输入类型与格式后重新提交。",
    )


def _field_problems(exc: ValueError) -> dict:
    """取模型校验失败涉及的字段与错误类型，供文案区分不同约束。"""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return {}
    problems = {}
    for item in errors():
        loc = item.get("loc") or ()
        name = next((str(part) for part in loc if not str(part).isdigit()), "")
        if name:
            problems.setdefault(name, set()).add(str(item.get("type", "")))
    return problems


def _plain_fields(problems: dict) -> str:
    labels = [EXPENSE_FIELD_LABELS.get(name, name) for name in sorted(problems)]
    return "、".join(labels) if labels else "未知字段"


def _failed_fields(exc: ValueError) -> set:
    """取模型校验失败涉及的字段名；拿不到定位时返回空集。"""
    return set(_field_problems(exc))


def validate_expense_entry(db: Any, account_id: int,
                           expense: ExpenseCreate) -> None:
    """费用入账前的全部业务校验（两个入口共用，写库之前执行）。

    合法值判定复用 `_reject_illegal_values`，不在这里再写一份——同一个判据
    抄两遍，改一处漏一处就是「两个入口结果不一致」的来源。
    """
    _reject_illegal_values({
        "category": expense.category,
        "functional_category": expense.functional_category,
    })

    if expense.amount is None or expense.amount <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"金额必须大于 0，收到：{expense.amount}"},
            ai_instruction="STOP_RETRYING. 金额是用户明确给出的业务事实；缺失时先问用户，不要填 0 或补估算值。",
        )

    if expense.expense_date is None:
        raise missing_field("expense_date")

    # 已月结拦截由派发闸门统一执行（CreateExpense/UpdateExpense 的 business_date_field
    # 声明），这里不再重复判——同一笔费用只保留一条 PERIOD_CLOSED 文案。
    private_advance = expense.payment_method == "private_advance"
    if private_advance and (not (expense.advancer_name or "").strip()
                            or expense.advance_date is None):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付费用须填写实际垫付人及垫付日期"},
            ai_instruction="STOP_RETRYING. 请确认垫付人和实际垫付日期，不得猜测。")
    if private_advance and expense.advance_date != expense.expense_date:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "费用日期与垫付日期不同，请先登记公司应付费用，再按实际日期登记个人垫付款"},
            ai_instruction="STOP_RETRYING. 请分开登记费用和付款，分别使用真实发生日期。")


def resolve_payment_status(expense: ExpenseCreate) -> str:
    """新建费用的付款状态由业务事实决定，不由调用方传入。"""
    return "paid" if expense.payment_method == "private_advance" else "unpaid"


def find_replayed_expense(db, account_id, expense):
    """同账本内同 request_id 已建单时返回该费用行，否则 None。

    幂等判定的唯一实现：派发器的重放钩子与 handler 都调这里，不各写一份查询。
    """
    from models import Expense, PersonalAdvance

    if expense is None:
        return None
    request_id = (expense.request_id or "").strip() or None
    if not request_id:
        return None
    existing = db.query(Expense).filter(
        Expense.account_id == account_id,
        Expense.request_id == request_id,
    ).first()
    if existing is None:
        return None

    before_day = existing.expense_date_l1.date() if existing.expense_date_l1 else None
    private_changed = False
    if existing.payment_method == "private_advance":
        from services.personal_advance_link import LINKED_EXPENSE_TYPE
        links = db.query(PersonalAdvance).filter_by(account_id=account_id,
            settled_entity_type=LINKED_EXPENSE_TYPE, settled_entity_id=existing.id).all()
        if len(links) != 1 or links[0].advance_date_l1 is None or links[0].amount_l2 != existing.amount_l1:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                data={"details": "原费用真实垫付人、日期或关联金额未唯一核实，禁止按同键盲目回执"})
        linked = links[0]
        private_changed = (linked.advancer_name != (expense.advancer_name or "").strip()
                           or linked.advance_date_l1.date() != expense.advance_date)
    if (private_changed or existing.amount_l1 != expense.amount
            or before_day != expense.expense_date
            or existing.category != expense.category
            or existing.functional_category != expense.functional_category
            or existing.payment_method != expense.payment_method
            or (existing.description or "") != expense.description
            or (existing.image_url or "") != (expense.image_url or "")):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"expense_id": existing.id, "amount": float(existing.amount_l1),
                  "details": f"费用单 #{existing.id} 已登记 {existing.amount_l1:.2f} 元，"
                             "与本次提交不同。本次未新增、未修改。"},
            ai_instruction=(
                "STOP_RETRYING. 用 list_expenses 核对本账本原费用、原日期、类别、金额和应付状态。"
                "改口不是第二笔，不要换号重记，也不要说已更新。"
            ),
        )
    return existing



def expense_journal_source(expense, expense_id=None):
    """Same input fields/settlement mapping for impact planning and actual journal posting."""
    from finance_integration import EXPENSE_ACCOUNT_CODE_MAP
    from account_codes import ACCOUNTS_PAYABLE, ADMINISTRATIVE_EXPENSES, OTHER_PAYABLES, PAYROLL_PAYABLE
    from operation_result import EntityType

    expense_code = (EXPENSE_ACCOUNT_CODE_MAP.get(expense.category)
                    or EXPENSE_ACCOUNT_CODE_MAP.get(expense.functional_category)
                    or ADMINISTRATIVE_EXPENSES)
    credit_code = (OTHER_PAYABLES if expense.payment_method == "private_advance"
                   else PAYROLL_PAYABLE if expense.category == "工资" else ACCOUNTS_PAYABLE)
    payable_key = credit_code == ACCOUNTS_PAYABLE
    return {"amount": expense.amount, "date": expense.expense_date,
            "expense_account_code": expense_code, "credit_account_code": credit_code,
            "bank_account_id": None, "partner_id": expense_id if payable_key else None,
            "partner_type": EntityType.EXPENSE.value if payable_key else None,
            "source_model": EntityType.EXPENSE.value, "source_id": expense_id}



def require_expense_reversible(db, account_id: int, expense_id: int):
    """Read original expense, payment-allocation and advance-repayment facts."""
    from models import Expense
    from services.personal_advance_link import get_linked_expense_advance

    expense = db.query(Expense).filter(
        Expense.id == expense_id,
        Expense.account_id == account_id,
    ).first()
    if not expense:
        raise BusinessError(code=ErrorCode.EXPENSE_NOT_FOUND, data={"expense_id": expense_id})

    if getattr(expense, "is_reversed", False):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用 #{expense_id} 已被冲红，不可重复操作"},
            ai_instruction="STOP_RETRYING. 该费用已冲红。",
        )

    from services.expense_payment_allocations import allocated_amount
    if allocated_amount(db, account_id, expense_id) > 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用 #{expense_id} 已通过分摊付款结清或部分结清，请先冲红对应付款再冲红费用",
                  "expense_id": expense_id},
            ai_instruction="STOP_RETRYING. 该费用的 2202 已被分摊付款核销，先冲红付款再冲费用。",
        )

    advance = get_linked_expense_advance(db, account_id, expense_id)
    if advance:
        import models
        # 归属真相源是分配明细（#305）：有活跃分配行即视为有未冲红偿还
        active_repayments = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
            models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
            models.PersonalAdvanceRepaymentAllocation.advance_id == advance.id,
            models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
        ).count()
        if active_repayments:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "该费用关联的垫付明细存在未冲红偿还，请先冲红偿还记录"},
                ai_instruction=f"STOP_RETRYING. 请先冲红垫付明细 #{advance.id} 的全部偿还记录。")

    return expense, advance

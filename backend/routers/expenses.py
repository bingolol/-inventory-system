from datetime import date, datetime
from decimal import InvalidOperation
from fastapi import APIRouter, Body, Depends, Query
from errors import BusinessError, ErrorCode, legal_values_text
from sqlalchemy import func as sqlfunc
from sqlalchemy.orm import Session
from typing import Optional

from database import get_db
from models import Expense
from schemas import ExpenseCreate, ExpenseUpdate, ExpenseListResponse
from schemas.expense import EXPENSE_ACCOUNTING_FIELDS
from account_dep import get_account_id, get_operator
from dependencies import Pagination
from enums import EXPENSE_CATEGORIES
import crud
from crud.invoice_linkage import bulk_has_invoice
from services.expense_entry import build_expense, build_expense_update
from uow import unit_of_work
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from commands.base import dispatch
from commands.cash_commands import CreateExpense, UpdateExpense, ReverseExpense, DeleteExpense
from operation_result import EntityType

router = APIRouter()

# 创建契约有、更新契约没有的回显字段：前端编辑弹窗原样带回，不是「想改」。
# 只认这几个具名键，其余未知字段仍由契约层拒绝——不认识的字段名不能静默丢弃。
_CREATE_ONLY_ECHO_FIELDS = ("payment_status", "advancer_name", "advance_date")


@router.get("", response_model=ExpenseListResponse)
async def get_expenses(
    category: Optional[str] = None,
    year: Optional[int] = None,
    pag: Pagination = Depends(),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """获取费用列表，支持筛选；合计与计数按整个筛选集算，不受分页影响"""
    filters = [Expense.account_id == account_id]

    if category:
        filters.append(Expense.category == category)
    if year:
        start_date = datetime(year, 1, 1)
        end_date = datetime(year + 1, 1, 1)
        filters += [Expense.expense_date_l1 >= start_date, Expense.expense_date_l1 < end_date]

    query = db.query(Expense).filter(*filters)
    total = query.count()
    # 冲红费用仍留在列表里（审计可追溯），但不是已发生的费用，合计要排除。
    amount_total = _d(db.query(
        sqlfunc.coalesce(sqlfunc.sum(Expense.amount_l1), 0)
    ).filter(*filters, Expense.is_reversed == False).scalar())
    expenses = query.offset(pag.skip).limit(pag.limit).all()
    
    # 批量派生查询:哪些费用有发票关联(单一真相源,取代 ORM has_invoice 列)
    invoiced_ids = bulk_has_invoice(db, account_id, EntityType.EXPENSE.value, [e.id for e in expenses])

    # 转换为响应模型
    expense_outs = []
    for expense in expenses:
        expense_outs.append({
            "id": expense.id,
            "account_id": expense.account_id,
            "category": expense.category,
            "functional_category": expense.functional_category,
            "amount": float(expense.amount_l1),
            "expense_date": expense.expense_date_l1.isoformat() if expense.expense_date_l1 else None,
            "has_invoice": (expense.id in invoiced_ids),
            "payment_method": expense.payment_method,
            "payment_status": expense.payment_status,
            "is_reversed": bool(expense.is_reversed),
            "description": expense.description,
            "image_url": expense.image_url or "",
            "created_at": expense.created_at.isoformat() if expense.created_at else None,
        })
    
    return ExpenseListResponse(total=total, items=expense_outs, amount_total=amount_total.quantize(Q2, rounding=ROUND_HALF_UP))


@router.post("")
async def create_expense(
    body: dict = Body(...),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """创建费用。

    请求体先交给 `services.expense_entry.build_expense` 转换，再由命令层做业务校验。
    不用 pydantic 直接注入：那样缺字段会在依赖注入阶段变成 422 VALIDATION_ERROR，
    而 MCP 侧报 TRUTH_SOURCE_FIELD_MISSING——同一笔业务两个入口给出不同错误码。
    合法值与月结校验只在命令层执行一次，路由层不重复判。
    """
    expense = build_expense(body)
    with unit_of_work(db):
        result = dispatch(CreateExpense(account_id=account_id, operator=operator, expense=expense), db)
    return result


@router.put("/{expense_id}")
async def update_expense(
    expense_id: int,
    body: dict = Body(...),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """更新费用：只允许改不进凭证的字段（说明、图片）。

    进凭证的字段（金额、类别、功能分类、业务日期、付款方式）一旦真的改值就拒绝，
    这类更正必须走「冲红原费用 + 按正确值重新登记」。

    前端编辑弹窗提交的是**全量表单**（`frontend/src/views/Expenses.vue` 的
    beforeSubmit 在编辑态也回传所有字段），所以这里先把与现值相同的进凭证字段
    剔掉，只把真正的变更交给契约层——否则「只改一句说明」也会被当成改金额而 422。
    适配层查库只做载荷收敛，业务拒绝（真的改值）仍发生在 dispatch 之前。
    """
    body = _drop_unchanged_accounting_fields(db, account_id, expense_id, body)
    expense_update = build_expense_update(body)

    with unit_of_work(db):
        result = dispatch(UpdateExpense(account_id=account_id, operator=operator, expense_id=expense_id, expense_update=expense_update), db)
    return result


def _drop_unchanged_accounting_fields(db: Session, account_id: int,
                                      expense_id: int, body: dict) -> dict:
    """把「与原单现值相同」的进凭证字段从载荷里剔掉，只留真实变更。

    比较必须按字段类型来，不能用字符串直接比：前端传的是 JSON 数值与
    `YYYY-MM-DD` 字符串，库里是 `Decimal` 与 `datetime`，直接比会永远不相等，
    等于没剔。查不到原单时原样返回——让命令层照旧报 EXPENSE_NOT_FOUND。

    同时剔掉创建契约有、更新契约没有的回显字段（付款状态与垫付信息）：前端编辑
    弹窗把它们一起回传，但它们不是「想改」，只是原样带回。真正的未知字段仍然
    照旧被拒——不认识的字段名不能静默丢弃。
    """
    cleaned = {field: value for field, value in body.items()
               if field not in _CREATE_ONLY_ECHO_FIELDS}

    guarded = [field for field in EXPENSE_ACCOUNTING_FIELDS if field in cleaned]
    if not guarded:
        return cleaned

    expense = db.query(Expense).filter(
        Expense.id == expense_id,
        Expense.account_id == account_id,
    ).first()
    if expense is None:
        return cleaned

    current = {
        "amount": expense.amount_l1,
        "category": expense.category,
        "functional_category": expense.functional_category,
        "expense_date": expense.expense_date_l1,
        "payment_method": expense.payment_method,
    }
    for field in guarded:
        if _same_value(field, cleaned[field], current[field]):
            cleaned.pop(field)
    return cleaned


def _same_value(field: str, submitted, current) -> bool:
    """按字段类型判「提交值与现值相同」；类型不可比时按「不同」处理（宁可拒绝）。

    进凭证的五个字段在 `Expense` 上都是 `nullable=False`，现值不会是 None；
    提交值为 None 说明调用方想把它清空，属于「改值」，一律按不同处理。
    """
    if submitted is None or current is None:
        return False
    if field == "amount":
        try:
            return _d(submitted).quantize(Q2, rounding=ROUND_HALF_UP) == \
                _d(current).quantize(Q2, rounding=ROUND_HALF_UP)
        except (InvalidOperation, ValueError):
            return False
    if field == "expense_date":
        submitted_day = _as_date(submitted)
        return submitted_day is not None and submitted_day == _as_date(current)
    return str(submitted).strip() == str(current).strip()


def _as_date(value):
    """把 `YYYY-MM-DD` / ISO 时间串 / date / datetime 统一成 date；解析不了返回 None。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value).strip()).date()
    except ValueError:
        return None


@router.post("/{expense_id}/reverse")
async def reverse_expense(
    expense_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """红冲费用：冲红总账凭证 + 标记费用为已冲红（不物理删除，保留审计轨迹）"""
    with unit_of_work(db):
        result = dispatch(ReverseExpense(account_id=account_id, operator=operator, expense_id=expense_id), db)
    return result


@router.delete("/{expense_id}")
async def delete_expense(
    expense_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """删除费用"""
    with unit_of_work(db):
        result = dispatch(DeleteExpense(account_id=account_id, operator=operator, expense_id=expense_id), db)
    return result

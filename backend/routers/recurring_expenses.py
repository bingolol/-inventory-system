"""周期费用计划 API — 防漏录（第二批）

只读写"计划"与"逐月判定"两张表；补录费用一律走既有 POST /api/expenses（CreateExpense），
本路由不生成费用、不生成凭证、不写银行流水。
"""

from datetime import date
from decimal import Decimal
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from account_dep import get_account_id, get_operator
from commands.base import dispatch
from commands.recurring_expense_commands import (
    list_plan_gaps,
    plan_payload,
    request_body_fingerprint,
)
from commands.recurring_plan_commands import (
    CreateRecurringPlan,
    LinkRecurringPlanExpense,
    MarkRecurringPlanPeriod,
    UnlinkRecurringPlanPeriod,
)
from database import get_db
from models import RecurringExpensePlan
from uow import unit_of_work

router = APIRouter()


class PlanCreateRequest(BaseModel):
    category: str
    functional_category: str
    period_start: str = Field(..., description="计划生效属期 YYYY-MM（含）")
    period_end: Optional[str] = Field(
        None, description="计划结束属期 YYYY-MM（含）；空=长期有效，不猜结束月")
    amount_kind: str = Field(..., description="金额性质：confirmed/estimated/unknown")
    amount: Optional[Decimal] = Field(
        None, description="计划金额；unknown 时必须留空，不填 0")
    fact_source: str = Field(..., description="事实来源：谁在何时依据什么确定该计划")
    notes: str = ""
    request_id: Optional[str] = Field(
        None, max_length=100,
        description="客户端生成的幂等请求号；同账本唯一。重试须复用原号并逐字节"
                    "复用第一次的请求体，方可返回首次结果；请求体有任何字节差异"
                    "（含空格、小数位、字段顺序）复用原号都会被拒绝；"
                    "留空表示本次不参与重试判定")


class PlanPeriodMarkRequest(BaseModel):
    plan_id: int
    period: str = Field(..., description="属期 YYYY-MM")
    state: str = Field(..., description="not_applicable 本月不适用 / missing 本月确认未发生")
    notes: str = ""


class LinkItemRequest(BaseModel):
    period: str = Field(..., description="原属期 YYYY-MM（须在计划覆盖范围内）")
    amount: Decimal = Field(
        ..., description="该属期分摊金额；各期合计必须与费用单总额精确相等")


class LinkPlanExpenseRequest(BaseModel):
    plan_id: int = Field(..., description="周期费用计划 ID")
    expense_id: int = Field(..., description="要关联的已有费用单 ID（同类别、未冲红）")
    items: List[LinkItemRequest] = Field(
        ..., description="每期一行：属期 + 分摊金额；期内不重，合计必须等于费用单总额")
    notes: str = ""
    request_id: Optional[str] = Field(
        None, max_length=100,
        description="客户端生成的幂等请求号；同账本唯一。重试须复用原号并逐字节"
                    "复用第一次的请求体，方可返回首次结果；请求体有任何字节差异"
                    "（含空格、小数位、字段顺序）复用原号都会被拒绝；"
                    "留空表示本次不参与重试判定")


class UnlinkPlanPeriodRequest(BaseModel):
    plan_id: int = Field(..., description="周期费用计划 ID")
    period: str = Field(..., description="要撤销关联的属期 YYYY-MM")
    notes: str = ""


@router.get("")
def list_plans(account_id: int = Depends(get_account_id),
               db: Session = Depends(get_db)):
    """计划清单（只读）。金额未知原样返回 None，不填 0。"""
    rows = db.query(RecurringExpensePlan).filter(
        RecurringExpensePlan.account_id == account_id,
    ).order_by(RecurringExpensePlan.id).all()
    return [plan_payload(row) for row in rows]


async def get_raw_body(request: Request) -> bytes:
    """读取客户端提交的原始请求体字节，供载荷指纹使用。"""
    return await request.body()


@router.post("")
def create_recurring_plan(body: PlanCreateRequest,
                          raw_body: bytes = Depends(get_raw_body),
                          account_id: int = Depends(get_account_id),
                          operator: str = Depends(get_operator),
                          db: Session = Depends(get_db)):
    """登记周期费用计划：只写计划表，不产生费用/凭证/流水。"""
    with unit_of_work(db):
        result = dispatch(CreateRecurringPlan(
            account_id=account_id, operator=operator,
            category=body.category,
            functional_category=body.functional_category,
            period_start=body.period_start,
            period_end=body.period_end,
            amount_kind=body.amount_kind,
            amount=body.amount,
            fact_source=body.fact_source,
            notes=body.notes,
            request_id=body.request_id,
            payload_fingerprint=request_body_fingerprint(raw_body),
        ), db)
    return result


@router.get("/gaps")
def plan_gaps(period: str = Query(..., description="属期 YYYY-MM"),
              account_id: int = Depends(get_account_id),
              db: Session = Depends(get_db)):
    """某属期的周期费用缺漏提示（只读）：没有计划就不猜该有什么支出。"""
    return list_plan_gaps(db, account_id, period)


@router.post("/periods")
def mark_period(body: PlanPeriodMarkRequest,
                account_id: int = Depends(get_account_id),
                operator: str = Depends(get_operator),
                db: Session = Depends(get_db)):
    """用户显式判定某属期：不适用 / 确认未发生。这是用户表态，不是程序推断。"""
    with unit_of_work(db):
        result = dispatch(MarkRecurringPlanPeriod(
            account_id=account_id, operator=operator,
            plan_id=body.plan_id, period=body.period,
            state=body.state, notes=body.notes,
        ), db)
    return result


@router.post("/links")
def link_plan_expense(body: LinkPlanExpenseRequest,
                      raw_body: bytes = Depends(get_raw_body),
                      account_id: int = Depends(get_account_id),
                      operator: str = Depends(get_operator),
                      db: Session = Depends(get_db)):
    """把一张已有费用单按原属期批量关联到计划：只写提醒元数据，
    不产生费用/凭证/流水；已月结属期照常可关联。"""
    with unit_of_work(db):
        result = dispatch(LinkRecurringPlanExpense(
            account_id=account_id, operator=operator,
            plan_id=body.plan_id, expense_id=body.expense_id,
            items=[{"period": item.period, "amount": item.amount}
                   for item in body.items],
            notes=body.notes,
            request_id=body.request_id,
            payload_fingerprint=request_body_fingerprint(raw_body),
        ), db)
    return result


@router.post("/links/cancel")
def unlink_plan_period(body: UnlinkPlanPeriodRequest,
                       account_id: int = Depends(get_account_id),
                       operator: str = Depends(get_operator),
                       db: Session = Depends(get_db)):
    """撤销某属期的费用关联（软撤销留痕）：原费用单与分摊金额保留可回查。"""
    with unit_of_work(db):
        result = dispatch(UnlinkRecurringPlanPeriod(
            account_id=account_id, operator=operator,
            plan_id=body.plan_id, period=body.period,
            notes=body.notes,
        ), db)
    return result

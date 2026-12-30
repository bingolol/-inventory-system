"""财务管理查询 API — 只读，跨账本隔离"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import get_db
from models_finance import (
    LedgerAccount, AccountMove,
)
from services.finance_reads import (
    account_balances, existing_ledger_id, partner_balance_aging, trial_balance,
)
from account_dep import get_account_id
from dependencies import Pagination
from schemas import PaginatedResponse
from errors import BusinessError, ErrorCode


# ── 响应模型 ──

class AccountChartItem(BaseModel):
    id: int
    code: str
    name: str
    account_type: str
    parent_id: Optional[int] = None
    is_leaf: bool = True
    is_active: bool = True
    balance: Decimal = Decimal("0")

    model_config = {"from_attributes": True}


class AccountMoveSummary(BaseModel):
    id: int
    name: Optional[str] = None
    move_type: str
    date: date
    state: str = "draft"
    amount_total: Decimal = Field(validation_alias="amount_total_l2")
    # 对外字段名保持 source_model，列已统一为 source_type（#211）
    source_model: Optional[str] = Field(None, validation_alias="source_type")
    source_id: Optional[int] = None
    tax_declaration_id: Optional[int] = None
    tax_declaration_kind: Optional[str] = None
    tax_source_status: Optional[str] = None
    tax_declaration_period: Optional[str] = None
    account_period_id: Optional[int] = None
    accounting_period: Optional[str] = None
    period_source_status: Optional[str] = None
    accounting_tax_kind: Optional[str] = None
    is_reversal: bool = False
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True, "populate_by_name": True}

    @classmethod
    def model_validate(cls, obj):
        if hasattr(obj, 'date_l1') and obj.date_l1:
            obj.date = obj.date_l1
        return super().model_validate(obj)


class AccountMoveLineOut(BaseModel):
    id: int
    account_code: str = ""
    account_name: str = ""
    debit: Decimal = Decimal("0")
    credit: Decimal = Decimal("0")
    partner_id: Optional[int] = None
    partner_type: Optional[str] = None
    amount_residual: Decimal = Field(default=Decimal("0"), validation_alias="amount_residual_l2")
    reconciled: bool = False


class AccountMoveDetail(AccountMoveSummary):
    lines: list[AccountMoveLineOut] = []


class TrialBalanceRow(BaseModel):
    code: str
    name: str
    debit: Decimal = Decimal("0")
    credit: Decimal = Decimal("0")


class TrialBalanceReport(BaseModel):
    rows: list[TrialBalanceRow] = []
    total_debit: Decimal = Decimal("0")
    total_credit: Decimal = Decimal("0")
    balanced: bool = True


class PartnerBalanceOut(BaseModel):
    partner_id: int
    partner_type: str
    balance: Decimal = Decimal("0")
    account_type: Optional[str] = None
    aging: Optional[dict[str, Decimal]] = None

router = APIRouter()


@router.get("/accounts/chart")
def get_account_chart(
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """获取当前账本的科目表（扁平列表，含实时余额）"""
    rows = account_balances(db, account_id)
    if rows is None:
        return {"items": []}

    items = [AccountChartItem(
        id=acct_id,
        code=code,
        name=name,
        account_type=account_type,
        parent_id=parent_id,
        is_leaf=is_leaf,
        is_active=is_active,
        balance=balance,
    ) for acct_id, code, name, account_type, parent_id, is_leaf, is_active, balance in rows]

    return {"items": items}


@router.get("/journal/moves")
def get_journal_moves(
    date_from: Optional[str] = Query(None, description="起始日期 YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, description="截止日期 YYYY-MM-DD"),
    move_type: Optional[str] = Query(None, description="凭证类型: sale_order/purchase_order/receipt/payment/expense"),
    state: Optional[str] = Query(None, description="状态: draft/posted"),
    pag: Pagination = Depends(),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """凭证列表（分页，支持日期/类型/状态过滤）"""
    ledger_id = existing_ledger_id(db, account_id)
    if ledger_id is None:
        return PaginatedResponse(total=0, items=[])

    query = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id
    )

    if date_from:
        query = query.filter(AccountMove.date_l1 >= date_from)
    if date_to:
        query = query.filter(AccountMove.date_l1 <= date_to)
    if move_type:
        query = query.filter(AccountMove.move_type == move_type)
    if state:
        query = query.filter(AccountMove.state == state)

    total = query.count()
    moves = query.order_by(
        AccountMove.date_l1.desc(), AccountMove.id.desc()
    ).offset(pag.skip).limit(pag.limit).all()

    from services.tax_voucher_source import describe_tax_voucher_reference
    return PaginatedResponse(
        total=total,
        items=[AccountMoveSummary.model_validate(m).model_copy(update=describe_tax_voucher_reference(db,account_id,m)) for m in moves],
    )


@router.get("/journal/moves/{move_id}")
def get_journal_move(
    move_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """凭证详情（含所有分录行 + 科目编码/名称）"""
    ledger_id = existing_ledger_id(db, account_id)
    if ledger_id is None:
        raise BusinessError(
            code=ErrorCode.JOURNAL_MOVE_NOT_FOUND,
            data={"move_id": move_id}
        )

    move = db.query(AccountMove).filter(
        AccountMove.id == move_id,
        AccountMove.ledger_id == ledger_id,
    ).first()

    if not move:
        raise BusinessError(
            code=ErrorCode.JOURNAL_MOVE_NOT_FOUND,
            data={"move_id": move_id}
        )

    acct_ids = list(set(
        line.ledger_account_id for line in move.line_ids
    ))
    accounts = db.query(LedgerAccount).filter(
        LedgerAccount.id.in_(acct_ids)
    ).all()
    acct_map = {a.id: a for a in accounts}

    lines = [
        AccountMoveLineOut(
            id=line.id,
            account_code=acct_map[line.ledger_account_id].code if line.ledger_account_id in acct_map else "",
            account_name=acct_map[line.ledger_account_id].name if line.ledger_account_id in acct_map else "",
            debit=line.debit_l2,
            credit=line.credit_l2,
            partner_id=line.partner_id,
            partner_type=line.partner_type,
            amount_residual_l2=line.amount_residual_l2,
            reconciled=line.reconciled,
        )
        for line in move.line_ids
    ]

    from services.tax_voucher_source import describe_tax_voucher_reference
    return AccountMoveDetail(
        id=move.id,
        name=move.name,
        move_type=move.move_type,
        date=move.date_l1,
        state=move.state,
        amount_total=move.amount_total_l2,
        source_model=move.source_type,
        source_id=move.source_id,
        is_reversal=move.is_reversal,
        created_at=move.created_at,
        **describe_tax_voucher_reference(db,account_id,move),
        lines=lines,
    )


@router.get("/reports/trial-balance")
def get_trial_balance(
    date: str = Query(..., description="日期 YYYY-MM-DD"),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """试算平衡表"""
    result = trial_balance(db, account_id, date)
    if result is None:
        return TrialBalanceReport()

    return TrialBalanceReport(
        rows=[TrialBalanceRow(**r) for r in result["rows"]],
        total_debit=result["total_debit"],
        total_credit=result["total_credit"],
        balanced=result["balanced"],
    )


@router.get("/receivable/partner/{partner_id}")
def get_partner_receivable(
    partner_id: int,
    partner_type: str = Query(..., pattern="^(customer|supplier)$"),
    as_of_date: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="截止日期 YYYY-MM-DD，默认当天"),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """往来余额 + 账龄分析"""
    acct_type = "asset_receivable" if partner_type == "customer" else "liability_payable"
    ledger_id = existing_ledger_id(db, account_id)
    if ledger_id is None:
        return PartnerBalanceOut(partner_id=partner_id, partner_type=partner_type,
                                 balance=Decimal("0"), account_type=acct_type, aging=None)

    as_of = as_of_date or date.today().isoformat()
    balance, aging = partner_balance_aging(
        db, account_id, partner_id, partner_type, acct_type, as_of,
    )

    return PartnerBalanceOut(
        partner_id=partner_id,
        partner_type=partner_type,
        balance=balance,
        account_type=acct_type,
        aging=aging,
    )

"""银行对账 API"""
from decimal import Decimal
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import get_db
from utils import get_or_404
from utils.period import period_bounds
from account_dep import get_account_id, get_operator
from commands.base import dispatch
from commands.bank_reconcile import (
    ImportBankStatement, ReconcileBank, ForceMatchBankReconciliation,
    ConfirmBankReconciliation, GenerateReconciliationEntry,
)
from errors import BusinessError, ErrorCode, semantic_details_error
from commands.bank_commands import CreateBankEntry
from enums import BankEntryKind, EVIDENCE_SOURCE_TYPE_PATTERN
from lineage import reads
from models_bank import BankReconciliation, BankStatement, BankStatementLine, ReconciliationItem

router = APIRouter()


class StmtLine(BaseModel):
    transaction_date: str
    # 金额是十进制真相（对账单原文数字），不用 float 承载，避免二进制浮点伪差
    amount: Decimal
    description: str = ""


class ImportStatementBody(BaseModel):
    bank_account_id: int = Field(..., description="银行账户ID：余额依据只归属该账户，不自动选首个")
    period_start: str
    period_end: str
    opening_balance: Optional[Decimal] = Field(None, description="银行原文期初余额；银行没给就留空，不是 0")
    closing_balance: Optional[Decimal] = Field(None, description="银行原文期末余额；银行没给就留空，不是 0")
    basis_source_type: str = Field(..., pattern=EVIDENCE_SOURCE_TYPE_PATTERN,
                                   description="余额依据的录入方式；取值由 enums.EvidenceSourceType 派生")
    basis_source_detail: str = Field(..., description="依据正文：原件路径与指纹、观察时点、勾稽说明")
    basis_confirmed: bool = Field(..., description="该余额依据是否已人工核对确认")
    lines: List[StmtLine] = []


@router.post("/bank/statement")
def import_bank_statement(
    body: ImportStatementBody,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    import traceback, logging
    logger = logging.getLogger("inventory")
    try:
        return dispatch(ImportBankStatement(
            account_id=account_id, operator=operator,
            bank_account_id=body.bank_account_id,
            period_start=body.period_start, period_end=body.period_end,
            opening_balance=body.opening_balance, closing_balance=body.closing_balance,
            basis_source_type=body.basis_source_type,
            basis_source_detail=body.basis_source_detail,
            basis_confirmed=body.basis_confirmed,
            lines=[l.model_dump() for l in body.lines],
        ), db)
    except BusinessError:
        raise
    except Exception as e:
        logger.error(f"导入对账单失败: {e}\n{traceback.format_exc()}")
        # 异常原文只进日志，响应给语义化话术（Error-AP1）
        raise semantic_details_error(ErrorCode.VALIDATION_ERROR, "导入对账单失败")


@router.get("/bank/statement/{stmt_id}")
@reads(BankStatement.opening_balance_l1)
@reads(BankStatement.closing_balance_l1)
@reads(BankStatementLine.amount_l1)
@reads(BankStatementLine.transaction_date_l1)
def get_bank_statement(
    stmt_id: int,
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    import models_bank
    stmt = get_or_404(db, models_bank.BankStatement, stmt_id, account_id)
    lines = db.query(models_bank.BankStatementLine).filter(
        models_bank.BankStatementLine.statement_id == stmt_id,
    ).all()
    return {
        "id": stmt.id, "bank_account_id": stmt.bank_account_id,
        "period_start": stmt.period_start.isoformat(),
        "period_end": stmt.period_end.isoformat(),
        # 银行没给的那一端就是 None（没依据），不折成 0 冒充银行原文
        "opening_balance": None if stmt.opening_balance_l1 is None else float(stmt.opening_balance_l1),
        "closing_balance": None if stmt.closing_balance_l1 is None else float(stmt.closing_balance_l1),
        "basis_source_type": stmt.basis_source_type,
        "basis_source_detail": stmt.basis_source_detail,
        "basis_confirmed": stmt.basis_confirmed,
        "lines": [{"id": l.id, "transaction_date": l.transaction_date_l1.isoformat(),
                    "amount": float(l.amount_l1), "description": l.description,
                    "matched_tx_ids": l.matched_tx_ids} for l in lines],
    }


class ReconcileSeed(BaseModel):
    item_type: str
    amount: float
    direction: str = "in"
    source_dates: List[str] = []
    notes: str = ""


@router.post("/bank/reconcile")
def reconcile_bank(
    period: str = Query(...),
    seed: Optional[str] = Query(None),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    import json, traceback, logging
    logger = logging.getLogger("inventory")
    seeds: list = []
    if seed:
        try:
            seeds = json.loads(seed)
        except ValueError as exc:
            # 坏 JSON 是调用方可修正的输入错误：422 + 解析器给出的原因位置，不落到 500
            raise semantic_details_error(
                ErrorCode.VALIDATION_ERROR,
                f"对账单 JSON 解析失败：{exc}。seed 须为 JSON 数组字符串（期初未达账项种子）",
            )
    try:
        return dispatch(ReconcileBank(
            account_id=account_id, operator=operator,
            period=period, seed=seeds,
        ), db)
    except BusinessError:
        raise
    except Exception as e:
        logger.error(f"银行对账失败 period={period}: {e}\n{traceback.format_exc()}")
        # 异常原文只进日志，响应给语义化话术（Error-AP1）
        raise semantic_details_error(
            ErrorCode.VALIDATION_ERROR,
            "银行对账失败。请确认：1) 已导入对账单 2) 银行账户存在 3) 期初银行流水已录入",
        )


# book_balance / adjusted_* 三个 L4 是引擎算好的展示值：出口层只把它们读进响应，
# 不参与任何计算，所以这里的 @reads 是合法声明（作域分层见 lineage.SCOPES）
@router.get("/bank/reconciliation")
@reads(BankReconciliation.statement_balance_l1)
@reads(BankReconciliation.book_balance_l4)
@reads(BankReconciliation.adjusted_book_l4)
@reads(BankReconciliation.adjusted_statement_l4)
@reads(ReconciliationItem.amount_l2)
def get_reconciliation(
    period: str = Query(...),
    bank_account_id: Optional[int] = Query(None, gt=0),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    import models_bank, models
    try:
        period_start, _period_end = period_bounds(period)
    except ValueError as exc:
        raise semantic_details_error(ErrorCode.VALIDATION_ERROR, "对账期间不是有效月份") from exc
    banks = db.query(models.BankAccount).filter(
        models.BankAccount.account_id == account_id,
    )
    if bank_account_id is not None:
        banks = banks.filter(models.BankAccount.id == bank_account_id)
    ba = banks.first()
    if not ba:
        if bank_account_id is not None:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": bank_account_id})
        return {"exists": False, "statement_imported": False, "statement_ids": []}

    # Source references, not inferred balances: the existing statement read endpoint
    # returns original bank observations for these records including explicit nulls.
    statements = db.query(BankStatement.id).filter(
        BankStatement.account_id == account_id,
        BankStatement.bank_account_id == ba.id,
        BankStatement.period_start == period_start,
    ).order_by(BankStatement.id).all()
    statement_ids = [stmt.id for stmt in statements]
    rec = db.query(models_bank.BankReconciliation).filter(
        models_bank.BankReconciliation.bank_account_id == ba.id,
        models_bank.BankReconciliation.account_id == account_id,
        models_bank.BankReconciliation.period == period,
    ).first()
    if not rec:
        return {"exists": False, "bank_account_id": ba.id,
                "statement_imported": bool(statement_ids), "statement_ids": statement_ids}

    items = db.query(models_bank.ReconciliationItem).filter(
        models_bank.ReconciliationItem.reconciliation_id == rec.id,
    ).all()
    return {
        "exists": True, "bank_account_id": ba.id,
        "statement_imported": bool(statement_ids), "statement_ids": statement_ids,
        "book_balance_scope": "ledger_bank_deposits",
        "id": rec.id, "period": rec.period, "status": rec.status,
        "book_balance": float(rec.book_balance_l4), "statement_balance": float(rec.statement_balance_l1),
        "adjusted_book": float(rec.adjusted_book_l4), "adjusted_statement": float(rec.adjusted_statement_l4),
        "balanced": rec.balanced,
        "items": [{"id": i.id, "item_type": i.item_type, "amount": float(i.amount_l2),
                    "direction": i.direction, "resolved": i.resolved,
                    "action": i.action, "notes": i.notes} for i in items],
    }


class ForceMatchBody(BaseModel):
    stmt_line_ids: List[int]
    bank_tx_ids: List[int]
    reason: str


@router.post("/bank/reconciliation/{rec_id}/match")
def force_match(
    rec_id: int,
    body: ForceMatchBody,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    return dispatch(ForceMatchBankReconciliation(
        account_id=account_id, operator=operator,
        reconciliation_id=rec_id,
        stmt_line_ids=body.stmt_line_ids,
        bank_tx_ids=body.bank_tx_ids,
        reason=body.reason,
    ), db)


@router.post("/bank/reconciliation/{rec_id}/confirm")
def confirm_reconciliation(
    rec_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    return dispatch(ConfirmBankReconciliation(
        account_id=account_id, operator=operator,
        reconciliation_id=rec_id,
    ), db)


@router.post("/bank/reconciliation/{rec_id}/generate-entry")
def generate_reconciliation_entry(
    rec_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    return dispatch(GenerateReconciliationEntry(
        account_id=account_id, operator=operator,
        reconciliation_id=rec_id,
    ), db)


class BankEntryBody(BaseModel):
    entry_type: Literal[BankEntryKind.INTEREST_INCOME, BankEntryKind.BANK_FEE]  # enums.BankEntryKind 唯一词汇
    amount: float
    transaction_date: str  # YYYY-MM-DD
    description: str = ""
    bank_account_id: Optional[int] = Field(default=None, description="实际发生利息或手续费的本账本银行账户ID")


@router.post("/bank/entry")
def create_bank_entry(
    body: BankEntryBody,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """直接录入银行利息收入/手续费（无需走完整对账流程）"""
    return dispatch(CreateBankEntry(
        account_id=account_id,
        operator=operator,
        entry_type=body.entry_type,
        amount=body.amount,
        transaction_date=body.transaction_date,
        description=body.description,
        bank_account_id=body.bank_account_id,
    ), db)

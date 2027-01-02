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
    ConfirmBankReconciliation, GenerateReconciliationEntry, ConfirmReconciliationFee,
)
from errors import BusinessError, ErrorCode, semantic_details_error
from commands.bank_transaction_commands import CreateBankEntry
from services.reconciliation_inputs import current_inputs, fee_suggestion, original_seed
from enums import BankEntryKind, EVIDENCE_SOURCE_TYPE_PATTERN
from lineage import reads
from models_bank import BankReconciliation, BankStatement, BankStatementLine, ReconciliationItem
from schemas.bank_reconciliation import BankReconciliationReadOut, BankStatementReadOut
from schemas.action_receipts import ReconciliationRevisionOut, ReconciliationFeeConfirmationOut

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


@router.get("/bank/statement/{stmt_id}", response_model=BankStatementReadOut)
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
    bank_account_id: Optional[int] = Query(None, gt=0),
    statement_id: Optional[int] = Query(None, gt=0),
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
            period=period, seed=seeds, bank_account_id=bank_account_id, statement_id=statement_id,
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
@router.get("/bank/reconciliation", response_model=BankReconciliationReadOut)
@reads(BankReconciliation.statement_balance_l1)
@reads(BankReconciliation.book_balance_l4)
@reads(BankReconciliation.adjusted_book_l4)
@reads(BankReconciliation.adjusted_statement_l4)
@reads(ReconciliationItem.amount_l2)
def get_reconciliation(
    period: str = Query(...),
    bank_account_id: Optional[int] = Query(None, gt=0),
    statement_id: Optional[int] = Query(None, gt=0),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    from services.bank_statement_source import resolve_bank_scope, list_statement_candidates
    from services.bank_book_balance import read_bank_book_balances
    from services.accounting_periods import is_period_closed

    try:
        _period_start, period_end = period_bounds(period)
    except ValueError as exc:
        raise semantic_details_error(ErrorCode.VALIDATION_ERROR, "对账期间不是有效月份") from exc
    ba = resolve_bank_scope(db, account_id, bank_account_id)
    empty = {
        "exists": False, "bank_account_id": ba.id if ba else None,
        "statement_id": None, "statement_imported": False, "statement_ids": [],
        "eligible_statement_ids": [], "statement_candidates": [],
        "requires_bank_account": ba is None, "requires_statement_selection": False,
        "book_balance_scope": "unknown", "book_balance": None, "statement_balance": None,
        "adjusted_book": None, "adjusted_statement": None, "balanced": False,
        "legacy_pending": False, "can_reconcile": False, "can_confirm": False,
        "can_generate": False, "can_force_match": False, "can_revise": False, "history": [], "items": [],
    }
    if not ba:
        return {**empty, "reason_code": "bank_account_required"}

    candidates = list_statement_candidates(db, account_id, ba.id, period)
    eligible = [item["statement_id"] for item in candidates if item["eligible"]]
    records = db.query(BankReconciliation).filter_by(
        bank_account_id=ba.id, account_id=account_id, period=period,
    ).order_by(BankReconciliation.id).all()
    book = read_bank_book_balances(db, account_id, period_end)
    current = book["bank_balances"].get(ba.id) if book["status"] == "known" else None
    out = {**empty, "statement_ids": [item["statement_id"] for item in candidates],
           "eligible_statement_ids": eligible, "statement_candidates": candidates,
           "statement_imported": bool(eligible), "actual_book_balance": float(current) if current is not None else None}
    history=[r for r in records if r.superseded_by_id is not None]
    active=[r for r in records if r.superseded_by_id is None]
    money=lambda value: float(value) if value is not None else None
    out["history"]=[{"id":r.id,"status":r.status,"statement_id":r.statement_id,"superseded_by_id":r.superseded_by_id,
        "supersedes_id":r.supersedes_id,"correction_reason":r.correction_reason,"correction_operator":r.correction_operator,
        "archived_matches":r.archived_matches,"book_balance":money(r.book_balance_l4),
        "statement_balance":money(r.statement_balance_l1),"adjusted_book":money(r.adjusted_book_l4),
        "adjusted_statement":money(r.adjusted_statement_l4),"balanced":bool(r.balanced),"items":[{"id":i.id,"item_type":i.item_type,"amount":float(i.amount_l2),
            "direction":i.direction,"source_ids":i.source_ids,"resolved":i.resolved,"action":i.action,"generated_move_id":i.generated_move_id,
            "fee_kind":i.fee_kind,"fee_basis":i.fee_basis,"fee_confirmed_by":i.fee_confirmed_by,"notes":i.notes} for i in
            db.query(ReconciliationItem).filter_by(reconciliation_id=r.id).all()]} for r in history]
    if len(active) > 1 or (records and not active):
        return {**out, "exists": True, "legacy_pending": True, "reconciliation_ids": [r.id for r in records],
                "reason_code": "reconciliation_history_conflict"}
    rec = active[0] if active else None
    if rec is not None and rec.statement_id is None:
        # 原记录只读可追溯，但旧全账账载/原件未知不能宣称分户平账。
        return {**out, "exists": True, "id": rec.id, "period": rec.period,
                "legacy_pending": True, "status": "pending_review", "legacy_status": rec.status,
                "reason_code": "legacy_statement_unknown"}
    saved_id = rec.statement_id if rec else None
    selected = statement_id if statement_id is not None else (saved_id or (eligible[0] if len(eligible)==1 else None))
    if saved_id is not None and selected != saved_id:
        reason = "reconciliation_statement_conflict"
    elif selected is not None and selected not in eligible:
        reason = next((x["reason_code"] for x in candidates if x["statement_id"] == selected), "statement_scope_mismatch")
    elif selected is None:
        reason = "statement_selection_required" if len(eligible)>1 else "statement_source_required"
    elif current is None:
        reason = book["reason_code"]
    elif rec is not None and (rec.book_balance_l4 != current or not current_inputs(db, rec)):
        reason = "bank_book_source_changed"
    else:
        reason = None

    selected_info = next((x for x in candidates if x["statement_id"] == selected and x["eligible"]), None)
    out.update(statement_id=saved_id, selected_candidate_id=selected,
               requires_statement_selection=(len(eligible)>1 and selected is None),
               book_balance_scope="bank_account" if current is not None else "unknown",
               book_balance=float(current) if current is not None else None,
               statement_balance=float(selected_info["closing_balance"]) if selected_info else None,
               can_reconcile=reason is None, reason_code=reason)
    if rec is None:
        return out
    items = db.query(ReconciliationItem).filter_by(reconciliation_id=rec.id).all()
    pending_generate = any(not item.resolved and item.action == "generate_entry" and item.fee_kind is not None for item in items)
    safe = reason is None
    closed = is_period_closed(db, account_id, period_end)
    rows={line.id:line for line in db.query(BankStatementLine).filter_by(statement_id=rec.statement_id)}
    def item_payload(i):
        line=rows.get(i.source_ids[0]) if i.item_type in ("bank_paid_not_book","bank_received_not_book") and i.source_ids and len(i.source_ids)==1 else None
        eligible=bool(safe and not closed and rec.status!="confirmed" and line and not line.matched_tx_ids
                      and not i.resolved and not i.generated_move_id and not i.fee_kind and line.amount_l1
                      and i.amount_l2==abs(line.amount_l1) and i.direction==("out" if line.amount_l1<0 else "in"))
        return {"id":i.id,"item_type":i.item_type,"amount":float(i.amount_l2),"direction":i.direction,"resolved":i.resolved,
            "action":i.action if i.fee_kind else None,"notes":i.notes,"fee_kind":i.fee_kind,"fee_basis":i.fee_basis,
            "fee_confirmed_by":i.fee_confirmed_by,"generated_move_id":i.generated_move_id,
            "legacy_fee_unverified":bool(i.action=="generate_entry" and not i.fee_kind),
            "statement_line_id":line.id if line else None,
            "statement_line_date":line.transaction_date_l1.isoformat() if line else None,
            "statement_line_description":line.description if line else None,
            "fee_suggestion":fee_suggestion(line) if line else None,"can_confirm_fee":eligible}
    out.update(
        exists=True, id=rec.id, period=rec.period, status=rec.status if safe else "pending_review",
        legacy_pending=not safe, saved_statement_id=rec.statement_id, supersedes_id=rec.supersedes_id,
        correction_reason=rec.correction_reason,
        can_revise=bool(not closed and original_seed(rec) is not None and selected==rec.statement_id and current is not None
                        and selected in eligible and reason in (None,"bank_book_source_changed")),
        book_balance=float(rec.book_balance_l4) if safe else None,
        statement_balance=float(rec.statement_balance_l1) if safe else None,
        adjusted_book=float(rec.adjusted_book_l4) if safe else None,
        adjusted_statement=float(rec.adjusted_statement_l4) if safe else None,
        balanced=bool(rec.balanced and safe),
        can_confirm=bool(safe and rec.status!="confirmed" and rec.balanced and not pending_generate),
        can_generate=bool(safe and rec.status!="confirmed" and pending_generate and not closed),
        can_force_match=bool(safe and rec.status!="confirmed"),
        items=[item_payload(i) for i in items],
    )
    return out

class ReviseBankReconciliationBody(BaseModel):
    reason: str = Field(..., min_length=1, max_length=2000)
    seed: Optional[List[dict]] = None


@router.post("/bank/reconciliation/{rec_id}/revise", response_model=ReconciliationRevisionOut)
def revise_reconciliation(rec_id:int, body:ReviseBankReconciliationBody,
    account_id:int=Depends(get_account_id), operator:str=Depends(get_operator), db:Session=Depends(get_db)):
    rec=get_or_404(db,BankReconciliation,rec_id,account_id)
    seed=body.seed
    if seed is None:
        seed = original_seed(rec)
        if seed is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"历史未达种子原请求未保存，请提供确切原次种子，不猜填"})
    return dispatch(ReconcileBank(account_id=account_id,operator=operator,period=rec.period,
        bank_account_id=rec.bank_account_id,statement_id=rec.statement_id,seed=seed,
        replaces_id=rec.id,correction_reason=body.reason),db)


class ConfirmFeeKindBody(BaseModel):
    statement_line_id:int = Field(...,gt=0)
    fee_kind:Literal[BankEntryKind.BANK_FEE,BankEntryKind.INTEREST_INCOME]
    basis:str = Field(...,min_length=1,max_length=2000)


@router.post("/bank/reconciliation/{rec_id}/items/{item_id}/confirm-fee", response_model=ReconciliationFeeConfirmationOut)
def confirm_fee_kind(rec_id:int,item_id:int,body:ConfirmFeeKindBody,
    account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
    return dispatch(ConfirmReconciliationFee(account_id=account_id,operator=operator,reconciliation_id=rec_id,
        item_id=item_id,statement_line_id=body.statement_line_id,fee_kind=body.fee_kind,basis=body.basis),db)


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

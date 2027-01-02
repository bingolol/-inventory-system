"""Read-only bank reconciliation source and current-version eligibility.

The command/impact layers select the explicit operation. The service
consumes the request's source fields (no concrete command type) and
the caller's existing session, without starting or committing transactions.
"""
from dataclasses import dataclass
from decimal import Decimal

from errors import BusinessError, ErrorCode
from models_bank import BankReconciliation, ReconciliationItem
from services.bank_statement_source import resolve_bank_scope, require_statement
from services.reconciliation_inputs import digest, read_reconciliation_book_balance
from utils.period import period_bounds
from utils.price import MONEY_TOLERANCE


def active_reconciliations(db, account_id, bank_account_id, period):
    return db.query(BankReconciliation).filter_by(account_id=account_id,
        bank_account_id=bank_account_id, period=period, superseded_by_id=None).all()


def reconciliation_inputs(db, account_id, bank_account_id, period, statement_id, seed, replaces_id=None, reason=None):
    statement = require_statement(db, account_id, bank_account_id, period, statement_id)
    _start, cutoff = period_bounds(period)
    book_balance = read_reconciliation_book_balance(db, account_id, bank_account_id, cutoff)
    seed_fingerprint = digest(seed)
    existing = active_reconciliations(db, account_id, bank_account_id, period)
    if replaces_id is not None:
        from services.accounting_periods import is_period_closed
        # The HTTP route may have loaded the predecessor before BEGIN IMMEDIATE.
        # Re-read actual committed linkage under the write lock; the identity
        # map from that earlier read cannot decide a concurrent replay.
        old = db.get(BankReconciliation, replaces_id, populate_existing=True)
        if (old is None or old.account_id != account_id or old.bank_account_id != bank_account_id
                or old.period != period or old.statement_id != statement.id or not (reason or "").strip()):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"更正必须指定同银行、同月、同原件的原调节表及原因"})
        if old.superseded_by_id:
            successor = db.get(BankReconciliation, old.superseded_by_id, populate_existing=True)
            if (len(existing)==1 and successor is not None and existing[0].id==successor.id
                    and successor.supersedes_id==old.id and successor.correction_reason==reason.strip()
                    and successor.seed_fingerprint==seed_fingerprint):
                return statement, book_balance, seed_fingerprint, successor
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={"details":"原调节表已更正；请读取当前版本，不重复或改变原因"})
        if len(existing)!=1 or existing[0].id!=old.id or old.seed_fingerprint!=seed_fingerprint:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"原调节表或种子事实不唯一，不能覆盖"})
        if is_period_closed(db, account_id, cutoff):
            raise BusinessError(code=ErrorCode.PERIOD_CLOSED,data={"period":period,"action":"更正银行调节表"})
        return statement, book_balance, seed_fingerprint, None
    if existing:
        if len(existing) == 1 and existing[0].statement_id == statement.id:
            if existing[0].seed_fingerprint != seed_fingerprint:
                raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={
                    "details": "同一银行原件已有调节表，但原次未达项目事实不同或未知，请核对正式更正",
                })
            return statement, book_balance, seed_fingerprint, existing[0]
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={
            "details": "该银行该月已有不同原件或历史未绑定的调节记录，保留旧记录待核；不能自动替换或重复生成",
        })
    return statement, book_balance, seed_fingerprint, None



def calculate_reconciliation_balances(db, rec):
    """Canonical read-only view of the explicitly owned bank's actual adjusted balances."""
    items = db.query(ReconciliationItem).filter(
        ReconciliationItem.reconciliation_id == rec.id, ReconciliationItem.resolved == False,
    ).all()
    _start, cutoff = period_bounds(rec.period)
    adj_book = read_reconciliation_book_balance(db, rec.account_id, rec.bank_account_id, cutoff)
    adj_stmt = rec.statement_balance_l1
    for it in items:
        amt = it.amount_l2
        if it.item_type in ("bank_received_not_book",):
            adj_book += amt
        elif it.item_type in ("bank_paid_not_book",):
            adj_book -= amt
        elif it.item_type in ("book_received_not_bank",):
            adj_stmt += amt
        elif it.item_type in ("book_paid_not_bank",):
            adj_stmt -= amt
        elif it.item_type == "adjustment":
            # adjustment: direction="in" 调整statement（对账单少了收入）
            #             direction="out" 调整book（系统少了支出）
            if it.direction == "in":
                adj_stmt += amt
            else:
                adj_book -= amt
    return adj_book,adj_stmt,abs(adj_book-adj_stmt)<=MONEY_TOLERANCE



@dataclass(frozen=True)
class ActualReconciliationBookBalance:
    """Persisted actual observation, never the independent expected balance."""
    reconciliation_id: int
    account_id: int
    bank_account_id: int
    period: str
    statement_id: int | None
    amount: Decimal | None


def assert_reconciliation_source_current(db, rec, *, actual_book: ActualReconciliationBookBalance):
    """Real bank original and current posted book side; no action on stale/unknown scope."""
    from services.bank_statement_source import require_reconciliation_statement
    from services.bank_book_balance import require_bank_book_balance
    from utils.period import period_bounds

    active=active_reconciliations(db,rec.account_id,rec.bank_account_id,rec.period)
    if rec.superseded_by_id or len(active)!=1 or active[0].id!=rec.id:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"历史调节表只读；请使用当前更正版本","reason_code":"reconciliation_superseded"})
    statement = require_reconciliation_statement(db, rec)
    _start, cutoff = period_bounds(rec.period)
    current = require_bank_book_balance(db, rec.account_id, rec.bank_account_id, cutoff)
    from services.reconciliation_inputs import current_inputs
    if (not isinstance(actual_book, ActualReconciliationBookBalance)
            or (actual_book.reconciliation_id, actual_book.account_id, actual_book.bank_account_id,
                actual_book.period, actual_book.statement_id)
            != (rec.id, rec.account_id, rec.bank_account_id, rec.period, rec.statement_id)
            or actual_book.amount != current or not current_inputs(db, rec)):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "原调节表登记后实际账载来源已经变化；核对并正式更正，不在旧表重复生成或确认",
            "reason_code": "bank_book_source_changed",
        })
    return statement


def resolve_new_reconciliation_source(cmd, db):
    """Resolve the requested bank and exact original before preparation or execution."""
    try:
        period_bounds(cmd.period)
    except ValueError as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "对账期间不是有效月份"}) from exc
    bank = resolve_bank_scope(db, cmd.account_id, cmd.bank_account_id)
    if bank is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "bank_account_id", "field_label": "当前账本明确银行账户（多户不得默认）"})
    statement = require_statement(db, cmd.account_id, bank.id, cmd.period, cmd.statement_id)
    return bank, statement


def read_reconciliation_creation(cmd, db):
    """Select creation/correction facts; caller verifies the actual observation for a prior row."""
    bank, statement = resolve_new_reconciliation_source(cmd, db)
    stmt, _balance, _fingerprint, rec = reconciliation_inputs(
        db, cmd.account_id, bank.id, cmd.period, statement.id,
        cmd.seed or [], cmd.replaces_id, cmd.correction_reason)
    return bank, stmt, rec


def find_reconciliation(cmd, db):
    """Select the explicit same-ledger row before actual observation verification."""
    rec = db.query(BankReconciliation).filter_by(id=cmd.reconciliation_id, account_id=cmd.account_id).first()
    if rec is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "调节表", "order_id": cmd.reconciliation_id})
    return rec

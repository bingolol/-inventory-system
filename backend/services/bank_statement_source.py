"""Canonical eligibility and explicit identity for actual bank statement evidence."""
from errors import BusinessError, ErrorCode
from models import BankAccount
from models_bank import BankStatement, BankStatementLine
from services.bank_balance import _usable, _self_consistent
from utils.period import period_bounds


def resolve_bank_scope(db, account_id, bank_account_id=None):
    q = db.query(BankAccount).filter_by(account_id=account_id)
    if bank_account_id is not None:
        bank = q.filter_by(id=bank_account_id).one_or_none()
        if bank is None:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": bank_account_id})
        return bank
    banks = q.order_by(BankAccount.id).limit(2).all()
    if len(banks) != 1:
        return None
    return banks[0]


def statement_evidence(db, account_id, bank_account_id, period, statement):
    """One source eligibility rule for write, read and independent source checks."""
    start, end = period_bounds(period)
    if statement.account_id != account_id or statement.bank_account_id != bank_account_id:
        return "statement_scope_mismatch"
    if statement.period_start != start or statement.period_end != end:
        return "statement_period_incomplete"
    if statement.basis_confirmed is not True:
        return "statement_unconfirmed"
    if not _usable(statement):
        return "statement_source_unknown"
    if statement.closing_balance_l1 is None:
        return "statement_closing_unknown"
    if not _self_consistent(db, statement):
        return "statement_inconsistent"
    if db.query(BankStatementLine.id).filter(
        BankStatementLine.statement_id == statement.id,
        (BankStatementLine.transaction_date_l1 < start) | (BankStatementLine.transaction_date_l1 > end),
    ).first() is not None:
        return "statement_line_outside_period"
    return None


def list_statement_candidates(db, account_id, bank_account_id, period):
    start, end = period_bounds(period)
    rows = db.query(BankStatement).filter(
        BankStatement.account_id == account_id, BankStatement.bank_account_id == bank_account_id,
        BankStatement.period_start <= end, BankStatement.period_end >= start,
    ).order_by(BankStatement.id).all()
    candidates = []
    for row in rows:
        reason = statement_evidence(db, account_id, bank_account_id, period, row)
        candidates.append({
            "statement_id": row.id, "period_start": row.period_start.isoformat(),
            "period_end": row.period_end.isoformat(), "basis_confirmed": row.basis_confirmed,
            "closing_balance": None if row.closing_balance_l1 is None else str(row.closing_balance_l1),
            "eligible": reason is None, "reason_code": reason,
        })
    return candidates


def require_statement(db, account_id, bank_account_id, period, statement_id=None):
    """No first/latest guessing; explicit id or a unique proven monthly source."""
    if statement_id is not None:
        statement = db.query(BankStatement).filter_by(
            id=statement_id, account_id=account_id, bank_account_id=bank_account_id,
        ).one_or_none()
        if statement is None:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "银行对账原件", "order_id": statement_id})
        reason = statement_evidence(db, account_id, bank_account_id, period, statement)
        if reason is None:
            return statement
    else:
        candidates = list_statement_candidates(db, account_id, bank_account_id, period)
        eligible = [row["statement_id"] for row in candidates if row["eligible"]]
        if len(eligible) == 1:
            return db.query(BankStatement).filter_by(
                id=eligible[0], account_id=account_id, bank_account_id=bank_account_id,
            ).one()
        reason = "statement_selection_required" if len(eligible) > 1 else "statement_source_required"
    messages = {
        "statement_scope_mismatch": "对账原件不属于本银行账户",
        "statement_period_incomplete": "对账原件不是该月完整起止日期",
        "statement_unconfirmed": "对账原件尚未人工确认",
        "statement_source_unknown": "对账原件缺可核实的余额依据",
        "statement_closing_unknown": "对账原件缺有效期末余额",
        "statement_inconsistent": "对账原件自身金额不一致",
        "statement_line_outside_period": "对账原件行日期不属于该月",
        "statement_selection_required": "存在多张合格原件，请明确选择原件",
        "statement_source_required": "没有本银行本月已核对的完整期末原件",
    }
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                        data={"details": messages[reason], "reason_code": reason})


def require_reconciliation_statement(db, reconciliation):
    if reconciliation.statement_id is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "statement_id", "field_label": "原调节表实际绑定银行原件（历史未核）"})
    return require_statement(db, reconciliation.account_id, reconciliation.bank_account_id,
                             reconciliation.period, reconciliation.statement_id)

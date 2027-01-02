"""Canonical eligibility and explicit identity for actual bank statement evidence."""
from decimal import Decimal, InvalidOperation
from enums import EVIDENCE_SOURCE_TYPE_LABELS
from errors import BusinessError, ErrorCode, legal_values_text
from models import BankAccount
from models_bank import BankStatement, BankStatementLine
from services.bank_account_source import require_bank_account
from utils import Q2, to_decimal
from utils.period import period_bounds
from utils.price import ROUND_HALF_UP


def statement_usable(statement: BankStatement) -> bool:
    """依据齐全且已确认才算观察点；存量无依据行不当锚点，也不编造依据。"""
    return (
        statement.basis_source_type in EVIDENCE_SOURCE_TYPE_LABELS
        and bool((statement.basis_source_detail or "").strip())
        and statement.basis_confirmed is True
        and (statement.opening_balance_l1 is not None
             or statement.closing_balance_l1 is not None)
    )


def statement_self_consistent(db, statement: BankStatement) -> bool:
    """对账单自身平不平：两端都给了且录了逐行时，期初+Σ发生额必须等于期末。

    只有对账单自己的行参与这个恒等式；账内流水与对账单的差额是未达账项，
    由银行调节表回答，不在这里当缺陷。
    """
    if statement.opening_balance_l1 is None or statement.closing_balance_l1 is None:
        return True
    lines = db.query(BankStatementLine.amount_l1).filter(
        BankStatementLine.statement_id == statement.id,
    ).all()
    if not lines:
        return True
    total = to_decimal(statement.opening_balance_l1)
    for (amount,) in lines:
        total += to_decimal(amount)
    return total.quantize(Q2, rounding=ROUND_HALF_UP) == to_decimal(
        statement.closing_balance_l1).quantize(Q2, rounding=ROUND_HALF_UP)


def resolve_bank_scope(db, account_id, bank_account_id=None):
    if bank_account_id is not None:
        return require_bank_account(db, account_id, bank_account_id)
    q = db.query(BankAccount).filter_by(account_id=account_id)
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
    if not statement_usable(statement):
        return "statement_source_unknown"
    if statement.closing_balance_l1 is None:
        return "statement_closing_unknown"
    if not statement_self_consistent(db, statement):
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


def _statement_amount(value, label):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"对账单{label}不是有效金额"}) from exc
    if (not amount.is_finite() or abs(amount) > Decimal("999999999999.99")
            or amount != amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"对账单{label}必须是有效、精确到分的金额"})
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _statement_date(value, label):
    from datetime import datetime
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"对账单{label}应为 YYYY-MM-DD"}) from exc


def prepare_statement_import(cmd, db):
    """Actual statement originals and exact replay lookup; no DML."""
    import models
    ba = db.query(models.BankAccount).filter_by(
        id=cmd.bank_account_id, account_id=cmd.account_id).first()
    if not ba:
        raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                            data={"bank_account_id": cmd.bank_account_id})
    period_start = _statement_date(cmd.period_start, "期间起点")
    period_end = _statement_date(cmd.period_end, "期间终点")
    if period_start > period_end:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "对账单期间起点不得晚于终点"})
    opening = _statement_amount(cmd.opening_balance, "期初余额")
    closing = _statement_amount(cmd.closing_balance, "期末余额")
    if opening is None and closing is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "opening_balance/closing_balance",
                                  "field_label": "对账单期初余额或期末余额（至少给出银行原文的一端）"})
    if cmd.basis_source_type not in EVIDENCE_SOURCE_TYPE_LABELS:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"余额依据录入方式不合法；合法值：{legal_values_text(EVIDENCE_SOURCE_TYPE_LABELS.values())}"})
    basis_detail = (cmd.basis_source_detail or "").strip()
    if not basis_detail:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "basis_source_detail",
                                  "field_label": "余额依据正文（原件路径与指纹、观察时点）"})
    if not isinstance(cmd.basis_confirmed, bool):
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "basis_confirmed",
                                  "field_label": "余额依据是否已人工核对确认"})

    facts = []
    for line in cmd.lines or []:
        raw_date = str(line.get("transaction_date") or "").strip()
        day = _statement_date(raw_date, "行交易日期 transaction_date")
        if not period_start <= day <= period_end:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "对账单行交易日期超出所报对账单起止期间"})
        raw_amount = line.get("amount")
        if raw_amount is None or (isinstance(raw_amount, str) and not raw_amount.strip()):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "对账单行缺少金额 amount，请按银行原文补齐"})
        facts.append((day, _statement_amount(raw_amount, "行金额"), line.get("description", "")))

    # 只复用同银行、同元数据、同逐行原文的同一次证据。冲突或不同来源
    # 保留独立原件，不能按相同金额/月份随意覆盖或认领。
    old = db.query(BankStatement).filter_by(
        bank_account_id=ba.id, account_id=cmd.account_id,
        period_start=period_start, period_end=period_end,
        opening_balance_l1=opening, closing_balance_l1=closing,
        basis_source_type=cmd.basis_source_type, basis_source_detail=basis_detail,
        basis_confirmed=cmd.basis_confirmed,
    ).order_by(BankStatement.id).all()
    exact = []
    for row in old:
        lines = db.query(BankStatementLine).filter_by(statement_id=row.id).order_by(BankStatementLine.id).all()
        if [(l.transaction_date_l1, l.amount_l1, l.description or "") for l in lines] == facts:
            exact.append(row)
    if len(exact) > 1:
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": "已有多份同事实的历史银行原件，请核对原件ID，不能盲选或重复导入"})
    return ba, period_start, period_end, opening, closing, basis_detail, facts, exact[0] if exact else None

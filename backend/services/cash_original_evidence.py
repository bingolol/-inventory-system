"""Read-only proof of the original cash document, funding event and posted voucher.

An idempotency key identifies a candidate; it is not proof that the candidate
has a complete actual financial chain. The caller owns authorization/transaction.
"""
from datetime import datetime
from decimal import Decimal

from account_codes import BANK_DEPOSITS, OTHER_PAYABLES
from enums import AccountMoveState
from errors import BusinessError, ErrorCode
from services.general_ledger_identity import get_existing_ledger
from lineage import reads
from models import BankAccount, BankTransaction, Payment, Receipt, PersonalAdvance
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from services.personal_advance_link import get_unique_linked_advance


def _invalid(details):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": details})


def _day(value):
    return value.date() if isinstance(value, datetime) else value


@reads(Payment.amount_l1)
@reads(Payment.payment_date_l1)
@reads(Payment.withholding_tax_amount_l1)
@reads(Receipt.amount_l1)
@reads(Receipt.receipt_date_l1)
@reads(BankTransaction.amount_l1)
@reads(BankTransaction.transaction_date_l1)
@reads(PersonalAdvance.amount_l2)
@reads(PersonalAdvance.advance_date_l1)
@reads(AccountMove.date_l1)
@reads(AccountMoveLine.debit_l2)
@reads(AccountMoveLine.credit_l2)
def require_original_cash_evidence(db, account_id, original, *, ledger_id=None):
    """Verify the actual original and funding leg, without posting or inferring a missing source."""
    if isinstance(original, Receipt):
        kind, method, day = EntityType.RECEIPT.value, original.receipt_method, _day(original.receipt_date_l1)
        withholding = Decimal("0")  # receipts have no withholding fact
    elif isinstance(original, Payment):
        kind, method, day = EntityType.PAYMENT.value, original.payment_method, _day(original.payment_date_l1)
        withholding = original.withholding_tax_amount_l1
    else:
        _invalid("原收付款类型未核实")
    if (original.account_id != account_id or day is None or original.amount_l1 is None
            or original.amount_l1 <= 0 or withholding is None or withholding < 0):
        _invalid("原收付款归属、实际金额或日期待核")
    ledger = get_existing_ledger(db, account_id)
    if ledger is None or (ledger_id is not None and ledger.id != ledger_id):
        _invalid("原收付款真实总账归属未核实")
    moves = db.query(AccountMove).filter_by(
        ledger_id=ledger.id, source_type=kind, source_id=original.id,
        is_reversal=False, state=AccountMoveState.POSTED).all()
    if len(moves) != 1 or moves[0].date_l1 != day or moves[0].move_type != kind:
        _invalid("原收付款与原凭证日期、来源或类型不一致或不唯一")
    move = moves[0]
    advance = get_unique_linked_advance(db, account_id, original.id) if isinstance(original, Payment) else None
    tx = db.get(BankTransaction, original.bank_transaction_id) if original.bank_transaction_id else None
    if method == "company":
        direction = "inflow" if isinstance(original, Receipt) else "outflow"
        if (tx is None or tx.account_id != account_id or tx.bank_account_id != original.bank_account_id
                or tx.source_type != kind or tx.source_id != original.id or tx.transaction_type != direction
                or tx.amount_l1 != original.amount_l1 or _day(tx.transaction_date_l1) != day
                or advance is not None):
            _invalid("原收付款与原银行流水归属、期间、方向或金额不一致")
        bank = db.get(BankAccount, tx.bank_account_id)
        if bank is None or bank.account_id != account_id:
            _invalid("原收付款实际银行账户不属于当前账本")
        if (original.source_type is not None or original.source_id is not None) and (
                original.source_type != EntityType.BANK_ENTRY.value or original.source_id != tx.id):
            _invalid("原收付款银行来源引用不一致")
        funding_code = BANK_DEPOSITS
    elif method == "private_advance" and isinstance(original, Payment):
        if (advance is None or advance.account_id != account_id or advance.amount_l2 != original.amount_l1
                or _day(advance.advance_date_l1) != day or original.bank_account_id is not None
                or original.bank_transaction_id is not None):
            _invalid("原付款关联个人垫付事实不完整")
        funding_code = OTHER_PAYABLES
    else:
        _invalid("原收付款实际资金来源未核实")

    # Compare the actual original voucher values with the independent stored
    # cash document. A balanced but wrong voucher is not an original receipt.
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id == move.id).all()
    count = db.query(AccountMoveLine).filter_by(move_id=move.id).count()
    if not rows or len(rows) != count or any(
        account.ledger_id != ledger.id or line.debit_l2 is None or line.credit_l2 is None
        or line.debit_l2 < 0 or line.credit_l2 < 0 or (line.debit_l2 > 0 and line.credit_l2 > 0)
        for line, account in rows
    ):
        _invalid("原收付款凭证分录与真实总账归属未核实")
    debit = sum((line.debit_l2 for line, _ in rows), Decimal("0"))
    credit = sum((line.credit_l2 for line, _ in rows), Decimal("0"))
    funding_debit = sum((line.debit_l2 for line, account in rows if account.code.startswith(funding_code)), Decimal("0"))
    funding_credit = sum((line.credit_l2 for line, account in rows if account.code.startswith(funding_code)), Decimal("0"))
    gross = original.amount_l1 + withholding
    if isinstance(original, Receipt):
        actual_funding = funding_debit == original.amount_l1 and funding_credit == 0
    else:
        actual_funding = funding_credit == original.amount_l1 and (method == "private_advance" or funding_debit == 0)
    if debit != gross or credit != gross or not actual_funding:
        _invalid("原收付款凭证实际借贷合计或资金科目金额与原单不一致")
    return move, tx, advance, day

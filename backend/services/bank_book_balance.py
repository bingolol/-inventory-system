"""Actual posted ledger bank balance by verifiable original bank owner.

Source identity is shared, but actual amount is read from posted 1002 journal lines,
not the external bank statement or the independent expected-amount check.
"""
from utils.price import ROUND_HALF_UP
from operation_result import EntityType
from collections import defaultdict
from decimal import Decimal

from account_codes import BANK_DEPOSITS
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger_id
from models import BankAccount, OpeningBalance
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from utils import Q2, to_decimal


def read_bank_book_balances(db, account_id, cutoff):
    from services.bank_source import resolve_bank_voucher_owners

    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return {"status": "unknown", "reason_code": "bank_book_ledger_unknown",
                "bank_balances": {}, "ledger_total": None}
    banks = {row.id for row in db.query(BankAccount.id).filter_by(account_id=account_id)}
    balances = {bank_id: Decimal("0.00") for bank_id in banks}
    rows = db.query(AccountMove, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.move_id == AccountMove.id,
    ).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMove.ledger_id == ledger_id, LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == BANK_DEPOSITS, AccountMove.state == "posted",
        AccountMove.date_l1 <= cutoff,
    ).all()
    amounts = defaultdict(lambda: [Decimal("0.00"), Decimal("0.00")])
    moves = {}
    for move, debit, credit in rows:
        moves[move.id] = move
        amounts[move.id][0] += to_decimal(debit)
        amounts[move.id][1] += to_decimal(credit)
    owners = resolve_bank_voucher_owners(db, account_id, list(moves.values()), cutoff)
    ledger_total = sum((d-c for d,c in amounts.values()), Decimal("0.00"))
    unknown = []
    for move_id, (debit, credit) in amounts.items():
        amount = debit - credit
        owner = owners.get(move_id) or {}
        if owner.get("status") != "known" or (debit and credit):
            unknown.append(move_id)
            continue
        if owner.get("owner_kind") == "opening_allocations":
            allocations = owner.get("allocations") or []
            sign = -1 if moves[move_id].is_reversal else 1
            original = db.get(AccountMove, owner.get("original_move_id"))
            opening = (db.query(OpeningBalance).filter_by(account_id=account_id, id=original.source_id).one_or_none()
                       if original is not None and original.source_type == EntityType.OPENING_BALANCE.value
                       and original.ledger_id == ledger_id and not original.is_reversal
                       and original.state == "posted" else None)
            # Map actual original opening voucher into its explicit raw allocation facts.
            # If actual 1002 cannot be fully explained by that exact allocation, no bank
            # is chosen by the difference, even when there is currently only one bank.
            if (opening is None or opening.date_l1 != original.date_l1 or not allocations
                or sum((to_decimal(a["amount_l1"]) for a in allocations), Decimal("0.00")) != opening.bank_balance_l1
                or any(a["bank_account_id"] not in banks or to_decimal(a["amount_l1"]) <= 0
                       for a in allocations)
                or sign * sum((to_decimal(a["amount_l1"]) for a in allocations), Decimal("0.00")) != amount):
                unknown.append(move_id)
                continue
            for a in allocations:
                balances[a["bank_account_id"]] += sign * to_decimal(a["amount_l1"])
            continue
        bank_id = owner.get("bank_account_id")
        if bank_id not in banks:
            unknown.append(move_id)
            continue
        balances[bank_id] += amount
    balances = {bank_id: amount.quantize(Q2, rounding=ROUND_HALF_UP) for bank_id, amount in balances.items()}
    if unknown or sum(balances.values(), Decimal("0.00")) != ledger_total:
        return {"status": "unknown", "reason_code": "bank_book_source_unknown", "bank_balances": {},
                "ledger_total": ledger_total.quantize(Q2, rounding=ROUND_HALF_UP), "unresolved_move_ids": unknown}
    return {"status": "known", "reason_code": None, "bank_balances": balances,
            "ledger_total": ledger_total.quantize(Q2, rounding=ROUND_HALF_UP)}


def require_bank_book_balance(db, account_id, bank_account_id, cutoff):
    result = read_bank_book_balances(db, account_id, cutoff)
    if result["status"] != "known" or bank_account_id not in result["bank_balances"]:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "bank_book_balance", "field_label": "当前银行逐户实际账载来源",
                                  "reason_code": result.get("reason_code")})
    return result["bank_balances"][bank_account_id]

"""Actual posted ledger bank balance by verifiable original bank owner.

Source identity is shared, but actual amount is read from posted 1002 journal lines,
not the external bank statement or the independent expected-amount check.
"""
from domain.ledger_sign import signed_by_side
from utils.price import ROUND_HALF_UP
from operation_result import EntityType
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from account_codes import BANK_DEPOSITS
from errors import BusinessError, ErrorCode
from services.general_ledger_identity import get_existing_ledger_id
from models import BankAccount, OpeningBalance, OpeningBalanceBankAllocation
from enums import AccountMoveState
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from utils import Q2, to_decimal
from utils.price import zero_if_absent


def read_bank_book_balances(db, account_id, cutoff):
    return _read_bank_book_balances(db, account_id, cutoff, excluded_move_ids=())


def _read_bank_book_balances(db, account_id, cutoff, *, excluded_move_ids):
    from services.bank_voucher_source import resolve_bank_voucher_owners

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
        AccountMove.id.not_in(excluded_move_ids),
    ).all()
    amounts = defaultdict(lambda: [Decimal("0.00"), Decimal("0.00")])
    moves = {}
    for move, debit, credit in rows:
        moves[move.id] = move
        amounts[move.id][0] += to_decimal(debit)
        amounts[move.id][1] += to_decimal(credit)
    owners = resolve_bank_voucher_owners(db, account_id, list(moves.values()), cutoff)
    ledger_total = sum((signed_by_side(d, c, "net") for d, c in amounts.values()), Decimal("0.00"))
    unknown = []
    for move_id, (debit, credit) in amounts.items():
        amount = signed_by_side(debit, credit, "net")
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


def _opening_binding_unknown():
    return {"status": "unknown", "reason_code": "opening_bank_book_source_unknown",
            "bank_balances": {}, "ledger_total": None}


def _opening_voucher_lines(db, move, ledger_id):
    """Read every physical line; a foreign/missing account or invalid side is not a zero."""
    rows = db.query(AccountMoveLine, LedgerAccount).outerjoin(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    lines = Counter()
    bank_debit = bank_credit = Decimal("0.00")
    for line, account in rows:
        debit = zero_if_absent(line.debit_l2)
        credit = zero_if_absent(line.credit_l2)
        if (account is None or account.ledger_id != ledger_id
                or not debit.is_finite() or not credit.is_finite()
                or not ((debit > 0 and credit == 0) or (credit > 0 and debit == 0))):
            return None
        lines[(line.ledger_account_id, debit, credit, line.partner_id, line.partner_type)] += 1
        if account.code == BANK_DEPOSITS:
            bank_debit += debit
            bank_credit += credit
    if not lines or sum(key[1] * n for key, n in lines.items()) != sum(
            key[2] * n for key, n in lines.items()):
        return None
    return lines, bank_debit, bank_credit


def _exact_opening_vouchers(db, opening, ledger_id):
    """All nominations for this exact source and its original pointer must agree."""
    moves = db.query(AccountMove).filter_by(
        source_type=EntityType.OPENING_BALANCE.value, source_id=opening.id,
    ).all()
    originals = [move for move in moves if move.is_reversal is False]
    if len(originals) != 1:
        return None
    original = originals[0]
    if (original.ledger_id != ledger_id or original.state != AccountMoveState.POSTED
            or original.date_l1 != opening.date_l1 or original.reversed_entry_id is not None
            or original.move_type != EntityType.OPENING_BALANCE.value
            or original.tax_declaration_id is not None or original.account_period_id is not None):
        return None
    original_lines = _opening_voucher_lines(db, original, ledger_id)
    if original_lines is None:
        return None
    lines, debit, credit = original_lines
    if debit != opening.bank_balance_l1 or credit != 0:
        return None
    links = db.query(AccountMove).filter_by(reversed_entry_id=original.id).all()
    if opening.is_reversed is False:
        return (original.id,) if len(moves) == 1 and not links else None
    if opening.is_reversed is not True or len(moves) != 2 or len(links) != 1:
        return None
    mirror = links[0]
    if (mirror.id not in {move.id for move in moves} or mirror.is_reversal is not True
            or mirror.ledger_id != ledger_id or mirror.state != AccountMoveState.POSTED
            or mirror.date_l1 != original.date_l1 or mirror.move_type != EntityType.REVERSE_ENTRY.value
            or mirror.tax_declaration_id is not None or mirror.account_period_id is not None):
        return None
    others = _opening_voucher_lines(db, mirror, ledger_id)
    if others is None:
        return None
    reversed_lines, reverse_debit, reverse_credit = others
    if (reverse_debit != 0 or reverse_credit != debit or reversed_lines != Counter({
            (aid, c, d, partner, kind): count for (aid, d, c, partner, kind), count in lines.items()})):
        return None
    # Any other pointer to the mirror contradicts a unique final original/reversal pair.
    if db.query(AccountMove.id).filter_by(reversed_entry_id=mirror.id).first() is not None:
        return None
    return original.id, mirror.id


def read_bank_book_balances_for_opening_binding(db, account_id, opening_id):
    """Read all actual other 1002 facts without assigning the exact pending original.

    Only the selected unallocated original, and proven zero-contribution historical
    pending pairs, may be omitted. The normal as-of book reader never omits them.
    """
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return _opening_binding_unknown()
    openings = db.query(OpeningBalance).filter_by(account_id=account_id).all()
    excluded = []
    found = False
    for opening in openings:
        amount = opening.bank_balance_l1
        if opening.id != opening_id and amount == 0:
            continue
        if amount is None or not amount.is_finite() or amount <= 0:
            return _opening_binding_unknown()
        vouchers = _exact_opening_vouchers(db, opening, ledger_id)
        if vouchers is None:
            return _opening_binding_unknown()
        allocations = db.query(OpeningBalanceBankAllocation).filter_by(
            opening_balance_id=opening.id,
        ).all()
        if opening.id == opening_id:
            if opening.bank_allocation_status != "pending" or opening.is_reversed is not False or allocations:
                return _opening_binding_unknown()
            found = True
            excluded.extend(vouchers)
        elif opening.bank_allocation_status == "pending" and opening.is_reversed is True and not allocations:
            excluded.extend(vouchers)
        elif opening.bank_allocation_status != "allocated" or not allocations or any(
                allocation.account_id != account_id for allocation in allocations):
            return _opening_binding_unknown()
        # Explicitly allocated history remains in the ordinary book inputs:
        # real per-bank owner and amount must match actual 1002, even after reversal.
    if not found:
        return _opening_binding_unknown()
    return _read_bank_book_balances(db, account_id, date.max, excluded_move_ids=tuple(excluded))


def require_bank_book_balance(db, account_id, bank_account_id, cutoff):
    result = read_bank_book_balances(db, account_id, cutoff)
    if result["status"] != "known" or bank_account_id not in result["bank_balances"]:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "bank_book_balance", "field_label": "当前银行逐户实际账载来源",
                                  "reason_code": result.get("reason_code")})
    return result["bank_balances"][bank_account_id]

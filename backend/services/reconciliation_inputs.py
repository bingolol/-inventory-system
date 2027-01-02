"""The frozen reconciliation inputs share one versioned JSON document.
Old list-only inputs remain available for explicit revision, never for approval.
"""
import hashlib
import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Dict

from errors import BusinessError, ErrorCode
from enums import INVOICE_DIRECTION_VALUES
from lineage import derives, reads
from models import BankTransaction, OpeningBalanceBankAllocation
from models_bank import BankReconciliation, BankStatementLine
from models_finance import AccountMoveLine
from utils.period import period_bounds
from utils.price import MONEY_TOLERANCE


@reads(BankStatementLine.amount_l1)
def fee_suggestion(line):
    """Only a read-side hint, never authorization or a posting classification."""
    import re
    text = (line.description or "").lower()
    if line.amount_l1 < 0 and ("手续费" in text or re.search(r"\b(?:bank fee|transfer fee|service charge|fee)\b", text)):
        return "bank_fee"
    if line.amount_l1 > 0 and ("结息" in text or "利息" in text or re.search(r"\binterest\b", text)):
        return "interest_income"
    return None


@reads(BankTransaction.transaction_date_l1)
def book_rows(db, account_id, bank_account_id, period):
    start, end = period_bounds(period)
    return db.query(BankTransaction).filter(
        BankTransaction.account_id == account_id,
        BankTransaction.bank_account_id == bank_account_id,
        BankTransaction.transaction_date_l1 >= datetime.combine(start, datetime.min.time()),
        BankTransaction.transaction_date_l1 < datetime.combine(end + timedelta(days=1), datetime.min.time()),
    ).order_by(BankTransaction.id).populate_existing().all()


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@reads(BankTransaction.amount_l1)
@reads(BankTransaction.transaction_date_l1)
def freeze_inputs(seed, rows):
    facts = [
        (tx.account_id, tx.bank_account_id, tx.id, tx.transaction_date_l1.isoformat(),
         tx.transaction_type, str(tx.amount_l1), tx.is_reversed, tx.source_type, tx.source_id)
        for tx in rows
    ]
    return {"version": 1, "seed": seed, "book_digest": digest(facts)}


def original_seed(rec):
    payload = rec.seed_payload
    if isinstance(payload, dict) and payload.get("version") == 1:
        payload = payload.get("seed")
    elif payload is None and rec.seed_fingerprint == digest([]):
        payload = []
    if isinstance(payload, list) and digest(payload) == rec.seed_fingerprint:
        return payload
    return None


def current_inputs(db, rec):
    seed = original_seed(rec)
    if seed is None or not isinstance(rec.seed_payload, dict):
        return False
    rows = book_rows(db, rec.account_id, rec.bank_account_id, rec.period)
    return rec.seed_payload == freeze_inputs(seed, rows)



@derives(BankReconciliation.book_balance_l4,
         from_fields=[AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
                      OpeningBalanceBankAllocation.amount_l1])
def read_reconciliation_book_balance(db, account_id, bank_account_id, cutoff):
    """Expected actual posted, explicitly owned bank balance for a reconciliation."""
    from services.bank_book_balance import require_bank_book_balance
    day = cutoff.date() if isinstance(cutoff, datetime) else cutoff
    return require_bank_book_balance(db, account_id, bank_account_id, day)


def reconciliation_lines_snapshot(lines):
    return [{"line_id": line.id, "matched_tx_ids": list(line.matched_tx_ids or []),
             "match_group_id": line.match_group_id, "is_fee": bool(line.is_fee)}
            for line in sorted(lines, key=lambda row: row.id)]


def plan_revision_matches(bank_txns, stmt_lines):
    """Retain previously established same-source matches only when actual sides still prove them.
    A correction does not silently overwrite a prior manual or fee-generated match."""
    tx_by_id = {tx.id: tx for tx in bank_txns}
    groups = {}
    for line in stmt_lines:
        ids = tuple(line.matched_tx_ids or ())
        if ids:
            if len(set(ids)) != len(ids) or any(i not in tx_by_id for i in ids):
                raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原匹配的真实资金来源已不可核，请人工处理，不覆盖原证据"})
            groups.setdefault(tuple(sorted(ids)), []).append(line)
    used = set()
    kept = {}
    for ids, lines in groups.items():
        if used.intersection(ids):
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原匹配存在重复资金来源"})
        bank = [Decimal(str(line.amount_l1)) for line in lines]
        book = [Decimal(str(tx_by_id[i].amount_l1)) * (1 if tx_by_id[i].transaction_type=="inflow" else -1) for i in ids]
        if len({x>0 for x in bank+book if x})>1 or abs(sum(bank)-sum(book))>MONEY_TOLERANCE:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原匹配方向或金额已不一致，不能重算覆盖"})
        used.update(ids)
        for line in lines:
            kept[line.id]=tuple(line.matched_tx_ids)
    kept.update(plan_statement_matches([tx for tx in bank_txns if tx.id not in used],
        [line for line in stmt_lines if line.id not in kept]))
    return kept


def seed_direction(seed_item: Dict) -> str:
    """对账项方向必须由调用方显式给出：缺值拒绝，不按流入猜测（G-40，#177）。"""
    direction = seed_item.get("direction")
    if direction not in INVOICE_DIRECTION_VALUES:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "direction", "field_label": "对账项方向",
                  "value": direction},
        )
    return direction


def plan_statement_matches(bank_txns, stmt_lines):
    """One pure source matcher. Ambiguous candidates remain unrecognized."""
    from itertools import combinations
    from collections import Counter

    def day(value):
        return value.date() if hasattr(value, "hour") else value

    def exact_candidates(sl):
        amount = Decimal(str(sl.amount_l1))
        return [tx for tx in bank_txns if (amount >= 0) == (tx.transaction_type == "inflow")
                and abs(abs(amount) - abs(Decimal(str(tx.amount_l1)))) <= MONEY_TOLERANCE
                and abs((day(sl.transaction_date_l1) - day(tx.transaction_date_l1)).days) <= 3]

    # A transaction that has multiple plausible originals never auto-matches.
    candidates = {sl.id: exact_candidates(sl) for sl in stmt_lines}
    use = Counter(tx.id for rows in candidates.values() for tx in rows)
    result = {sid: (rows[0].id,) for sid, rows in candidates.items() if len(rows) == 1 and use[rows[0].id] == 1}
    blocked = {tx.id for rows in candidates.values() for tx in rows}
    # Do not turn ambiguous exact rows into a guessed combination, or choose
    # one combination when a source also belongs to another plausible group.
    combos = {}
    for sl in stmt_lines:
        if candidates[sl.id]:
            continue
        amount = Decimal(str(sl.amount_l1)); sl_day = day(sl.transaction_date_l1)
        pool = [tx for tx in bank_txns if tx.id not in blocked
                and (amount >= 0) == (tx.transaction_type == "inflow")
                and 0 <= (sl_day - day(tx.transaction_date_l1)).days <= 18
                and abs(Decimal(str(tx.amount_l1))) <= abs(amount) + MONEY_TOLERANCE]
        if len(pool) > 10:
            # Not exhaustively provable inside bounded work; keep as evidence.
            combos[sl.id] = ()
            blocked.update(tx.id for tx in pool)
            continue
        found = []
        for size in range(2, len(pool)+1):
            for group in combinations(pool,size):
                ds = [day(tx.transaction_date_l1) for tx in group]
                if (sl_day-max(ds)).days > 3 or (max(ds)-min(ds)).days > 15:
                    continue
                if abs(sum(abs(Decimal(str(tx.amount_l1))) for tx in group) - abs(amount)) <= MONEY_TOLERANCE:
                    found.append(tuple(tx.id for tx in group))
        combos[sl.id] = tuple(found)
    counts = Counter(tx_id for groups in combos.values() for group in groups for tx_id in group)
    for sid, groups in combos.items():
        if len(groups) == 1 and all(counts[tx_id] == 1 and tx_id not in blocked for tx_id in groups[0]):
            result[sid] = groups[0]
    return result

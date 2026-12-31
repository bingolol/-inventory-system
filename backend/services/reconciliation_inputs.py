"""The frozen reconciliation inputs share one versioned JSON document.
Old list-only inputs remain available for explicit revision, never for approval.
"""
import hashlib
import json
from datetime import datetime, timedelta

from lineage import reads
from models import BankTransaction
from utils.period import period_bounds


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

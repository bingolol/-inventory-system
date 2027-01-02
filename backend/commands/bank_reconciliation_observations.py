"""Actual bank reconciliation observation adapter.

Independent bank book facts and source eligibility remain lower-level
services. This read-only adapter acquires the persisted actual comparison
value only for an explicitly selected reconciliation, with no write or lock.
"""
from services.bank_account_source import require_bank_account
from lineage import reads
from models_bank import BankReconciliation
from services import bank_fee_source, bank_reconciliation_source
from services.bank_reconciliation_source import ActualReconciliationBookBalance


@reads(BankReconciliation.book_balance_l4)
def read_actual_reconciliation_book(rec: BankReconciliation) -> ActualReconciliationBookBalance:
    return ActualReconciliationBookBalance(
        reconciliation_id=rec.id, account_id=rec.account_id, bank_account_id=rec.bank_account_id,
        period=rec.period, statement_id=rec.statement_id, amount=rec.book_balance_l4)


def assert_reconciliation_source_current(db, rec):
    return bank_reconciliation_source.assert_reconciliation_source_current(
        db, rec, actual_book=read_actual_reconciliation_book(rec))


def prepare_reconciliation_creation(cmd, db):
    bank, stmt, rec = bank_reconciliation_source.read_reconciliation_creation(cmd, db)
    if rec is not None:
        assert_reconciliation_source_current(db, rec)
    return bank, stmt, rec


def require_current_reconciliation(cmd, db):
    rec = bank_reconciliation_source.find_reconciliation(cmd, db)
    return rec, assert_reconciliation_source_current(db, rec)


def prepare_existing_reconciliation(cmd, db):
    rec, stmt = require_current_reconciliation(cmd, db)
    bank = require_bank_account(db, cmd.account_id, rec.bank_account_id)
    return bank, stmt, rec


def fee_confirmation_facts(cmd, db):
    rec, item = bank_fee_source.select_fee_confirmation(cmd, db)
    return bank_fee_source.fee_confirmation_facts(
        cmd, db, rec=rec, item=item, actual_book=read_actual_reconciliation_book(rec))


def fee_parent_sources(cmd, db):
    rec, pending, existing = bank_fee_source.select_fee_parent_sources(cmd, db)
    actual_book = read_actual_reconciliation_book(rec) if pending else None
    return bank_fee_source.fee_parent_sources(
        cmd, db, rec=rec, pending=pending, existing=existing, actual_book=actual_book)

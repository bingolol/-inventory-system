"""Bank-fee posting seam through the actual authorized bank write entries."""
from datetime import date
from decimal import Decimal

from models import BankAccount, BankTransaction
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from tests.integration.test_bank_source_convergence import opening_payload
from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot


def _ok(client, book, path, body):
    response = _scoped(client, "POST", path, book, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _setup(client, db):
    book = _new(client, "合成手续费原件账")
    bank = _ok(client, book, "/api/bank-accounts", {
        "bank_name": "合成原件银行", "account_number": "BF-ONLY", "balance": 0,
    })["id"]
    opened = _ok(client, book, "/api/opening-balances", opening_payload(
        "2026-01-01", "500", items=[{"bank_account_id": bank, "amount": "500"}]))
    assert opened["success"] is True
    db.expire_all()
    ledger = db.query(Ledger).filter_by(code="合成手续费原件账").one()
    assert db.get(BankAccount, bank).balance_l4 == Decimal("500")
    return book, bank, ledger.id


def _codes_by_line(db, move_id, ledger_id):
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == move_id, LedgerAccount.ledger_id == ledger_id).all()
    assert len(rows) == 2
    return {account.code: line for line, account in rows}


def _entry(client, book, bank, kind, amount):
    return _ok(client, book, "/api/bank/entry", {
        "entry_type": kind, "bank_account_id": bank, "amount": amount,
        "transaction_date": "2026-07-01", "description": "合成回单原文",
    })["entity_id"]


def _raw(client, book, bank, amount, direction):
    return _ok(client, book, "/api/bank-transactions", {
        "bank_account_id": bank, "transaction_type": direction, "amount": amount,
        "transaction_date": "2026-07-01", "description": "合成银行回单",
        "reference_no": "SEAM-RAW-001",
    })["id"]


def _move(db, ledger_id, tx):
    db.expire_all()
    return db.query(AccountMove).filter_by(
        ledger_id=ledger_id, source_type="bank_entry", source_id=tx,
        state="posted", is_reversal=False,
    ).one()


def _snapshot(db):
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))


def _financial_rows(db):
    # Replay may be audited; no new bank or voucher rows and no balance changes.
    rows = dict(_snapshot(db))
    return {key: rows[key] for key in (
        "bank_accounts", "bank_transactions", "account_moves", "account_move_lines",
        "ledger_account_balances",
    )}


class TestPostBankFeeJournal:
    def test_bank_fee_creates_account_move(self, client, db, fresh_tables):
        """Actual fee entry posts dr6603/cr1002 against its original bank row."""
        book, bank, lid = _setup(client, db)
        tx = _entry(client, book, bank, "bank_fee", "100")
        move = _move(db, lid, tx)
        assert move.move_type == "bank_fee_entry"
        assert move.date_l1 == date(2026, 7, 1)
        codes = _codes_by_line(db, move.id, lid)
        assert set(codes) == {"6603", "1002"}
        assert codes["6603"].debit_l2 == Decimal("100")
        assert codes["6603"].credit_l2 == Decimal("0")
        assert codes["1002"].credit_l2 == Decimal("100")
        assert codes["1002"].debit_l2 == Decimal("0")
        assert db.get(BankTransaction, tx).bank_account_id == bank
        assert db.get(BankAccount, bank).balance_l4 == Decimal("400")

    def test_bank_interest_creates_account_move(self, client, db, fresh_tables):
        """Actual interest entry posts dr1002/cr6603."""
        book, bank, lid = _setup(client, db)
        tx = _entry(client, book, bank, "interest_income", "50")
        move = _move(db, lid, tx)
        codes = _codes_by_line(db, move.id, lid)
        assert set(codes) == {"1002", "6603"}
        assert codes["1002"].debit_l2 == Decimal("50")
        assert codes["1002"].credit_l2 == 0
        assert codes["6603"].credit_l2 == Decimal("50")
        assert codes["6603"].debit_l2 == 0
        assert db.get(BankAccount, bank).balance_l4 == Decimal("550")

    def test_idempotent_same_source(self, client, db, fresh_tables):
        """Same actual bank source returns its original voucher; changed facts are not authorized."""
        book, bank, lid = _setup(client, db)
        tx = _raw(client, book, bank, "200", "outflow")
        path = f"/api/bank-transactions/{tx}/recognize"
        body = {"entry_type": "bank_fee", "basis": "合成真实扣费回单"}
        first = _ok(client, book, path, body)
        move = _move(db, lid, tx)
        assert first["data"]["move_id"] == move.id
        assert first["data"]["idempotent"] is False
        assert move.date_l1 == date(2026, 7, 1)
        codes = _codes_by_line(db, move.id, lid)
        assert codes["6603"].debit_l2 == codes["1002"].credit_l2 == Decimal("200")
        before = _financial_rows(db)
        replay = _ok(client, book, path, body)
        assert replay["data"]["idempotent"] is True
        assert replay["data"]["move_id"] == first["data"]["move_id"]
        assert _financial_rows(db) == before
        original = _snapshot(db)
        changed = _scoped(client, "POST", path, book, json={
            **body, "amount": "999", "transaction_date": "2026-07-02",
        })
        assert changed.status_code == 422, changed.text
        assert changed.json()["error"]["code"] == "VALIDATION_ERROR"
        assert _snapshot(db) == original

    def test_invalid_direction_raises(self, client, db, fresh_tables):
        """A real inflow cannot be represented by an outflow voucher or an unknown kind."""
        book, bank, lid = _setup(client, db)
        tx = _raw(client, book, bank, "100", "inflow")
        path = f"/api/bank-transactions/{tx}/recognize"
        before = _snapshot(db)
        for kind, status, code in (
            ("bank_fee", 409, "BANK_TRANSACTION_DIRECTION_MISMATCH"),
            ("invalid", 422, "BANK_ENTRY_KIND_INVALID"),
        ):
            rejected = _scoped(client, "POST", path, book, json={"entry_type": kind})
            assert rejected.status_code == status, rejected.text
            assert rejected.json()["error"]["code"] == code
            assert _snapshot(db) == before
        assert db.query(AccountMove).filter_by(
            ledger_id=lid, source_type="bank_entry", source_id=tx).count() == 0

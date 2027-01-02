"""Bank reconciliation TDD through the actual statement/book/confirmation boundaries."""
import json
from decimal import Decimal

from models_bank import BankReconciliation, BankStatementLine, ReconciliationItem
from tests.integration.test_bank_source_convergence import opening_payload
from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot


def _post(client, book, path, *, body=None, params=None):
    result = _scoped(client, "POST", path, book, json=body, params=params)
    assert result.status_code == 200, result.text
    return result.json()


def _get(client, book, path, *, params=None):
    result = _scoped(client, "GET", path, book, params=params)
    assert result.status_code == 200, result.text
    return result.json()


def _bank(client, book, number):
    return _post(client, book, "/api/bank-accounts", body={
        "bank_name": "合成实际银行" + number, "account_number": number, "balance": 0,
    })["id"]


def _opening(client, book, balances, *, day="2024-12-31"):
    amount = sum((Decimal(str(value)) for value in balances.values()), Decimal(0))
    return _post(client, book, "/api/opening-balances", body=opening_payload(
        day, amount, items=[{"bank_account_id": bank, "amount": str(value)}
                            for bank, value in balances.items()]))


def _opened_bank(client, initial):
    book = _new(client, "合成实际对账账")
    bank = _bank(client, book, "BANK-RECON")
    result = _opening(client, book, {bank: initial})
    assert result["success"] is True
    return book, bank


def _entry(client, book, bank, amt, kind, date):
    return _post(client, book, "/api/bank/entry", body={
        "bank_account_id": bank, "amount": str(amt), "entry_type": kind,
        "transaction_date": date, "description": "合成银行已入账回单",
    })["entity_id"]


def _statement(client, book, bank, opening, closing, lines=(), *, period="2025-01"):
    # These selected test months have 31 days; use the explicit original dates.
    return _post(client, book, "/api/bank/statement", body={
        "bank_account_id": bank, "period_start": period + "-01", "period_end": period + "-31",
        "opening_balance": opening, "closing_balance": closing,
        "basis_source_type": "system_query", "basis_source_detail": "合成银行原文逐行核对",
        "basis_confirmed": True,
        "lines": [{"transaction_date": day, "amount": str(value), "description": "合成原件行"}
                  for day, value in lines],
    })["id"]


def _reconcile(client, book, bank, statement, *, period="2025-01", seed=None):
    params = {"period": period, "bank_account_id": bank, "statement_id": statement}
    if seed is not None:
        params["seed"] = json.dumps(seed, ensure_ascii=False)
    result = _post(client, book, "/api/bank/reconcile", params=params)
    assert result["period"] == period and result["bank_account_id"] == bank
    assert result["statement_id"] == statement and result["book_balance_scope"] == "bank_account"
    return result


def _snapshot(db):
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))


class TestBankEngine:
    def test_seed_creates_items(self, client, db, fresh_tables):
        book, bank = _opened_bank(client, 1000)
        stmt = _statement(client, book, bank, "1000", "1000")
        seed = [
            {"item_type": "book_paid_not_bank", "amount": 500, "direction": "out",
             "source_dates": ["2024-12-28"], "notes": "支票"},
            {"item_type": "bank_received_not_book", "amount": 200, "direction": "in",
             "source_dates": ["2024-12-30"], "notes": "利息"},
        ]
        result = _reconcile(client, book, bank, stmt, seed=seed)
        assert Decimal(str(result["book_balance"])) == Decimal("1000")
        db.expire_all()
        rec = db.get(BankReconciliation, result["id"])
        assert rec.period == "2025-01" and rec.book_balance_l4 == Decimal("1000")
        items = db.query(ReconciliationItem).filter_by(reconciliation_id=rec.id).all()
        assert len(items) == 2
        assert {(item.item_type, item.amount_l2, item.direction, tuple(item.source_dates), item.notes)
                for item in items} == {
            ("book_paid_not_bank", Decimal("500"), "out", ("2024-12-28",), "支票"),
            ("bank_received_not_book", Decimal("200"), "in", ("2024-12-30",), "利息"),
        }
        assert all(not item.resolved for item in items)

    def test_1to1_match(self, client, db, fresh_tables):
        book, bank = _opened_bank(client, 1000)
        d1, d2 = "2025-01-05", "2025-01-08"
        income = _entry(client, book, bank, 500, "interest_income", d1)
        paid = _entry(client, book, bank, 200, "bank_fee", d2)
        stmt = _statement(client, book, bank, "1000", "1300", [(d1, 500), (d2, -200)])
        result = _reconcile(client, book, bank, stmt)
        assert result["balanced"] is True
        assert Decimal(str(result["book_balance"])) == Decimal("1300")
        actual = _get(client, book, f"/api/bank/statement/{stmt}")["lines"]
        assert len(actual) == 2
        assert {row["transaction_date"]: row["matched_tx_ids"] for row in actual} == {
            d1: [income], d2: [paid],
        }
        db.expire_all()
        lines = db.query(BankStatementLine).filter_by(statement_id=stmt).all()
        assert {row.transaction_date_l1.isoformat(): row.matched_tx_ids for row in lines} == {
            d1: [income], d2: [paid],
        }

    def test_combo_n1(self, client, db, fresh_tables):
        book, bank = _opened_bank(client, 1000)
        ids = [_entry(client, book, bank, value, "interest_income", day) for day, value in (
            ("2025-01-01", 100), ("2025-01-05", 200), ("2025-01-08", 300),
        )]
        stmt = _statement(client, book, bank, "1000", "1600", [("2025-01-10", 600)])
        result = _reconcile(client, book, bank, stmt)
        assert result["balanced"] is True and Decimal(str(result["book_balance"])) == Decimal("1600")
        line, = _get(client, book, f"/api/bank/statement/{stmt}")["lines"]
        assert set(line["matched_tx_ids"]) == set(ids) and len(line["matched_tx_ids"]) == 3
        db.expire_all()
        saved = db.query(BankStatementLine).filter_by(statement_id=stmt).one()
        assert set(saved.matched_tx_ids) == set(ids) and saved.match_group_id is not None

    def test_confirm(self, client, db, fresh_tables):
        book, bank = _opened_bank(client, 5000)
        d1 = "2025-01-05"
        tx = _entry(client, book, bank, 500, "interest_income", d1)
        stmt = _statement(client, book, bank, "5000", "5500", [(d1, 500)])
        rec = _reconcile(client, book, bank, stmt)
        assert rec["balanced"] is True and rec["status"] == "balanced"
        assert rec["book_balance"] == rec["statement_balance"] == 5500
        confirmation = _post(client, book, f"/api/bank/reconciliation/{rec['id']}/confirm")
        assert confirmation["status"] == "confirmed"
        db.expire_all()
        actual = db.get(BankReconciliation, rec["id"])
        assert actual.status == "confirmed" and actual.confirmed_at is not None and actual.confirmed_by
        assert actual.statement_id == stmt and actual.bank_account_id == bank
        read = _get(client, book, "/api/bank/reconciliation", params={
            "period": "2025-01", "bank_account_id": bank, "statement_id": stmt,
        })
        assert read["status"] == "confirmed" and read["can_confirm"] is False
        assert _get(client, book, f"/api/bank/statement/{stmt}")["lines"][0]["matched_tx_ids"] == [tx]
        before = _snapshot(db)
        replay = _post(client, book, f"/api/bank/reconciliation/{rec['id']}/confirm")
        assert replay["status"] == "confirmed" and replay["idempotent_replay"] is True
        assert _snapshot(db) == before


class TestBankAPI:
    def test_statement_get_returns_line_amounts(self, client, fresh_tables):
        """The statement detail must return its recorded L1 line, not a guessed derived amount."""
        book = _new(client, "合成银行原件逐行账")
        bank = _bank(client, book, "BANK-WIRE")
        stmt = _statement(client, book, bank, 3000, 3500, [("2025-01-05", 500)])
        body = _get(client, book, f"/api/bank/statement/{stmt}")
        assert body["bank_account_id"] == bank
        assert Decimal(str(body["opening_balance"])) == Decimal("3000")
        assert Decimal(str(body["closing_balance"])) == Decimal("3500")
        assert len(body["lines"]) == 1
        assert Decimal(str(body["lines"][0]["amount"])) == Decimal("500")
        assert body["lines"][0]["transaction_date"] == "2025-01-05"


class TestMonthEndGuard:
    """A real generated but unconfirmed bank reconciliation blocks month close."""

    def test_blocks_if_unconfirmed(self, client, db, fresh_tables):
        book, bank = _opened_bank(client, 1000)
        stmt = _statement(client, book, bank, "1000", "1000")
        rec = _reconcile(client, book, bank, stmt)
        assert rec["status"] == "balanced" and rec["balanced"] is True
        preview = _get(client, book, "/api/finance/month-close/preview", params={"period": "2025-01"})
        assert preview["bank_reconciliation"]["blocking"] is True
        assert preview["bank_reconciliation"]["all_confirmed"] is False
        assert preview["can_close"] is False
        before = _snapshot(db)
        rejected = _scoped(client, "POST", "/api/finance/month-close", book,
                           json={"period": "2025-01", "require_confirm": True})
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["code"] == "MONTH_END_PRECHECK_FAILED"
        assert "银行对账未完成" in rejected.json()["error"]["message"]
        assert _snapshot(db) == before

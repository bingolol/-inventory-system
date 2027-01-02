"""Actual fixed-asset disposal readback across the same three HTTP reads as its page."""
from decimal import Decimal

import pytest

from models import BankTransaction
from models_finance import AccountMove
from tests.integration.test_ledger_identity import _new, _physical_snapshot, _scoped


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _bank(client, book, tag):
    return _ok(_scoped(client, "POST", "/api/bank-accounts", book, json={
        "bank_name": "合成处置到账银行", "account_number": "SYNTH-" + tag, "balance": 0,
    }))["id"]


def _asset(client, book, tag):
    return _ok(_scoped(client, "POST", "/api/fixed-assets", book, json={
        "asset_code": "FA-" + tag, "name": "合成处置设备" + tag, "category": "电子设备",
        "original_value": "600", "salvage_rate": "0.05", "useful_life": 36,
        "depreciation_method": "年限平均法", "start_date": "2026-04-30",
        "accumulated_depreciation": 0, "status": "在用", "tax_rate": "0",
        "payment_method": "company",
    }))["id"]


def _dispose(client, book, asset_id, bank_id, *, amount="100", day="2026-06-10"):
    params = {"disposal_price": amount, "disposal_date": day}
    if bank_id is not None:
        params["bank_account_id"] = bank_id
    return _ok(_scoped(client, "POST", f"/api/fixed-assets/{asset_id}/dispose", book, params=params))


def _read_bank(client, book, bank_id):
    return _ok(_scoped(client, "GET", "/api/bank-transactions", book, params={
        "bank_account_id": bank_id, "page": 1, "page_size": 1000,
    }))


def _row(client, book, bank_id, tx_id):
    data = _read_bank(client, book, bank_id)
    matches = [r for r in data["items"] if r["id"] == tx_id]
    assert len(matches) == 1 and len(data["items"]) == data["total"], data
    return matches[0]


def _verify_original(client, book, asset_id, bank_id, receipt):
    # Match the actual page's three authorized readbacks; the receipt alone
    # does not prove the bank entry was assigned to its real journal.
    assert receipt["asset_id"] == asset_id
    assets = _ok(_scoped(client, "GET", "/api/fixed-assets", book, params={
        "status": "报废", "page": 1, "page_size": 1000,
    }))
    assert any(row["id"] == asset_id and row["account_id"] == book["id"]
               and row["status"] == "报废" for row in assets["items"])
    journal = _ok(_scoped(client, "GET", f"/api/finance/journal/moves/{receipt['voucher_id']}", book))
    assert journal["id"] == receipt["voucher_id"] and journal["source_id"] == asset_id
    assert journal["source_model"] == "fixed_asset_disposal" and journal["state"] == "posted"
    assert journal["is_reversal"] is False and journal["date"][:10] == "2026-06-10"
    tx = _row(client, book, bank_id, receipt["bank_transaction_id"])
    assert tx["account_id"] == book["id"] and tx["bank_account_id"] == bank_id
    assert tx["related_entity_type"] == "fixed_asset_disposal" and tx["related_entity_id"] == asset_id
    assert tx["is_reversed"] is False and tx["transaction_type"] == "inflow"
    assert tx["transaction_date"][:10] == "2026-06-10" and Decimal(tx["amount"]) == Decimal("100")
    return tx


def _blocked_reclaim(authority):
    for action in ("reverse", "recognize_fee", "recognize_interest", "create_unallocated_repayment"):
        assert authority["actions"][action]["allowed"] is False, authority


def test_positive_disposal_readback_has_exact_original_voucher_and_no_duplicate(client, db):
    book = _new(client, "disposal-readback-positive")
    bank_id = _bank(client, book, "positive")
    asset_id = _asset(client, book, "positive")
    # The bank choice read is itself scoped evidence, not a cached selected id.
    foreign_book = _new(client, "disposal-bank-choice-foreign")
    foreign_bank = _bank(client, foreign_book, "foreign-choice")
    before_choice = _physical_snapshot(db.get_bind())
    for current, expected_id, tail in ((book, bank_id, "positive"),
                                       (foreign_book, foreign_bank, "foreign-choice")):
        actual = _ok(_scoped(client, "GET", "/api/bank-accounts", current))
        assert actual["total"] == len(actual["items"]) == 1
        selected, = actual["items"]
        assert (selected["id"], selected["account_id"], selected["bank_name"], selected["account_number"]) == (
            expected_id, current["id"], "合成处置到账银行", "SYNTH-" + tail)
    assert bank_id != foreign_bank
    assert _physical_snapshot(db.get_bind()) == before_choice
    receipt = _dispose(client, book, asset_id, bank_id)
    assert receipt["replayed"] is False
    before = _physical_snapshot(db.get_bind())
    tx = _verify_original(client, book, asset_id, bank_id, receipt)
    authority = tx["source_authority"]
    assert authority["status"] == "linked_document"
    assert authority["source_refs"] == [{"entity_type": "fixed_asset_disposal", "entity_id": asset_id}]
    assert authority["voucher_id"] == receipt["voucher_id"], (authority, receipt)
    _blocked_reclaim(authority)
    assert _row(client, book, bank_id, tx["id"]) == tx
    assert _physical_snapshot(db.get_bind()) == before
    replay = _dispose(client, book, asset_id, bank_id)
    assert replay == {**receipt, "replayed": True}
    assert _physical_snapshot(db.get_bind()) == before
    assert _row(client, book, bank_id, tx["id"]) == tx
    # Zero-price disposal remains an actual original voucher without a cash event.
    zero = _asset(client, book, "zero")
    zero_receipt = _dispose(client, book, zero, None, amount="0")
    assert zero_receipt["bank_transaction_id"] is None
    assert _read_bank(client, book, bank_id)["total"] == 1


@pytest.mark.parametrize("corruption", ["wrong_local_source", "foreign_source", "unposted_voucher",
                                       "wrong_date", "wrong_amount"])
def test_disposal_readback_never_guesses_missing_or_conflicting_original(client, db, corruption):
    book = _new(client, "disposal-readback-" + corruption)
    bank_id = _bank(client, book, corruption)
    asset_id = _asset(client, book, "original")
    receipt = _dispose(client, book, asset_id, bank_id)
    tx_id = receipt["bank_transaction_id"]
    # Actual HTTP originals, then explicitly simulate an invalid historical
    # relationship. No raw writes occur through the product/API under test.
    other_book = other_bank = other_receipt = None
    if corruption == "wrong_local_source":
        other = _asset(client, book, "other")
        _dispose(client, book, other, bank_id)
        db.expire_all()
        db.load_history((db.get(BankTransaction, tx_id), {"source_id": other}))
    elif corruption == "foreign_source":
        other_book = _new(client, "foreign-disposal")
        other_bank = _bank(client, other_book, "foreign")
        other = _asset(client, other_book, "foreign")
        other_receipt = _dispose(client, other_book, other, other_bank)
        db.expire_all()
        db.load_history((db.get(BankTransaction, tx_id), {"source_id": other}))
    elif corruption == "unposted_voucher":
        db.expire_all()
        db.load_history((db.get(AccountMove, receipt["voucher_id"]), {"state": "draft"}))
    elif corruption == "wrong_date":
        from datetime import datetime
        db.expire_all()
        db.load_history((db.get(BankTransaction, tx_id), {"transaction_date_l1": datetime(2026, 6, 11)}))
    else:
        db.expire_all()
        db.load_history((db.get(BankTransaction, tx_id), {"amount_l1": Decimal("101.00")}))
    # load_history creates a different physical synthetic database. Obtain
    # its real browser session before the full-table zero-write snapshot.
    # Otherwise the fixture itself creates a fresh user_token on first read.
    visible = _ok(client.get("/api/accounts"))
    assert any(row["id"] == book["id"] and row["ledger_uid"] == book["ledger_uid"]
               for row in visible)
    if corruption == "foreign_source":
        assert other_book is not None and other_bank is not None and other_receipt is not None
        assert any(row["id"] == other_book["id"] and row["ledger_uid"] == other_book["ledger_uid"]
                   for row in visible)
    else:
        assert other_book is None and other_bank is None and other_receipt is None
    before = _physical_snapshot(db.get_bind())
    actual = _row(client, book, bank_id, tx_id)
    authority = actual["source_authority"]
    assert authority["voucher_id"] is None, authority
    assert authority["status"] in ("unknown", "conflict"), authority
    _blocked_reclaim(authority)
    assert _row(client, book, bank_id, tx_id) == actual
    if corruption == "wrong_local_source":
        # The two historically mislinked active bank rows can fall on
        # different pages. Prove absence of a guessed voucher on both pages.
        pages = []
        for page in (1, 2):
            one = _ok(_scoped(client, "GET", "/api/bank-transactions", book, params={
                "bank_account_id": bank_id, "page": page, "page_size": 1,
            }))
            assert one["total"] == 2 and len(one["items"]) == 1
            row = one["items"][0]
            assert row["source_authority"]["voucher_id"] is None
            assert row["source_authority"]["status"] in ("unknown", "conflict")
            _blocked_reclaim(row["source_authority"])
            pages.append(row["id"])
        assert len(set(pages)) == 2 and tx_id in pages
    else:
        # All other cases have only the one actual local disposal. The same
        # held-back proof must be returned even under a one-row page filter.
        one = _ok(_scoped(client, "GET", "/api/bank-transactions", book, params={
            "bank_account_id": bank_id, "page": 1, "page_size": 1,
        }))
        assert one["total"] == 1 and one["items"] == [actual]
    if corruption == "foreign_source":
        # The real other-ledger original's proof stays intact; the selected
        # ledger cannot expose it or use its numeric ID to nominate a voucher.
        foreign = _row(client, other_book, other_bank, other_receipt["bank_transaction_id"])
        assert foreign["source_authority"]["voucher_id"] == other_receipt["voucher_id"]
        denied = _scoped(client, "GET", f"/api/finance/journal/moves/{other_receipt['voucher_id']}", book)
        assert denied.status_code == 404 and "source_model" not in denied.json(), denied.text
    else:
        # The non-foreign branch still verifies the actual selected account
        # and transaction, rather than treating a skipped foreign check as proof.
        assert actual["id"] == tx_id and actual["account_id"] == book["id"]
        assert actual["bank_account_id"] == bank_id and authority["voucher_id"] is None
    assert _physical_snapshot(db.get_bind()) == before


def test_disposal_page_verification_does_not_use_per_row_queries(client, db):
    """Keep real 10/30 positive rows verified while the query count stays bounded."""
    import logging
    import re
    from sqlalchemy import event
    from database import get_engine

    book = _new(client, "disposal-readback-batch")
    bank_id = _bank(client, book, "batch")
    proofs = {}

    def create(start, end):
        for n in range(start, end):
            asset = _asset(client, book, f"batch-{n}")
            result = _dispose(client, book, asset, bank_id)
            assert result["asset_id"] == asset and result["replayed"] is False
            proofs[result["bank_transaction_id"]] = (asset, result["voucher_id"])

    def measure(total, size, page=1):
        params = {"bank_account_id": bank_id, "page": page, "page_size": size}
        # Warm the actual browser session and framework caches, not business
        # source results. The following GET must read independently.
        _ok(_scoped(client, "GET", "/api/bank-transactions", book, params=params))
        before = _physical_snapshot(db.get_bind())
        queries = []

        def observe(_conn, _cursor, statement, _parameters, _context, _executemany):
            queries.append(statement)

        engine = get_engine()
        event.listen(engine, "before_cursor_execute", observe)
        try:
            body = _ok(_scoped(client, "GET", "/api/bank-transactions", book, params=params))
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert body["total"] == total and len(body["items"]) == size
        assert len({row["id"] for row in body["items"]}) == size
        for row in body["items"]:
            asset, voucher = proofs[row["id"]]
            assert row["account_id"] == book["id"] and row["bank_account_id"] == bank_id
            assert row["related_entity_type"] == "fixed_asset_disposal" and row["related_entity_id"] == asset
            assert Decimal(row["amount"]) == Decimal("100")
            authority = row["source_authority"]
            assert authority["status"] == "linked_document" and authority["voucher_id"] == voucher
            _blocked_reclaim(authority)
        assert queries and all(re.match(r"\s*(?:SELECT|WITH)\b", q, re.I)
                               and not re.search(r"\b(?:INSERT|UPDATE|DELETE|REPLACE)\b", q, re.I)
                               for q in queries), queries
        assert _physical_snapshot(db.get_bind()) == before
        return len(queries)

    create(1, 11)
    ten = measure(10, 10)
    create(11, 31)
    thirty = measure(30, 30)
    smaller_page = measure(30, 10, page=2)
    # Exact count rather than a flaky wall-clock threshold. All requests have
    # one authenticated account, one period, one source family and one chunk.
    logging.getLogger(__name__).info("DISPOSAL_PAGE_SELECT_COUNTS %s %s %s",
                                     ten, thirty, smaller_page)
    assert ten == thirty == smaller_page, (ten, thirty, smaller_page)

"""Real scoped read-state transitions, with a distinct legacy-unverified control."""
from decimal import Decimal

from models_bank import BankReconciliation, ReconciliationItem
from tests.integration.test_bank_reconcile import _bank, _get, _opening, _post, _reconcile, _statement, _snapshot
from tests.integration.test_ledger_identity import _new, _scoped

URL = "/api/bank/reconciliation"


def _read(client, book, period="2026-03", bank=None):
    query = {"period": period}
    if bank is not None:
        query["bank_account_id"] = bank
    return _get(client, book, URL, params=query)


def test_get_empty_imported_generated_and_confirmed_distinct(client, db, fresh_tables):
    book = _new(client, "合成调节表状态账")
    empty = _read(client, book)
    assert empty["exists"] is False and empty["statement_imported"] is False
    assert empty["statement_ids"] == [] and empty["requires_bank_account"] is True
    assert empty["reason_code"] == "bank_account_required"
    assert empty["book_balance_scope"] == "unknown" and empty["book_balance"] is None
    assert empty["balanced"] is False and empty["can_confirm"] is False

    a, b = _bank(client, book, "TEST-A"), _bank(client, book, "TEST-B")
    # Match the two distinct original statement amounts from this test; the
    # 8.29 unbooked receipt is now real, so 132.71 + 8.29 = 141.
    result = _opening(client, book, {a: Decimal("132.71"), b: Decimal("222")},
                      day="2026-01-01")
    assert result["success"] is True
    source_id = _statement(client, book, a, None, 141, [("2026-03-10", "8.29")], period="2026-03")
    imported = _read(client, book, bank=a)
    assert imported["exists"] is False and imported["statement_imported"] is True
    assert imported["statement_ids"] == [source_id] and imported["bank_account_id"] == a
    assert imported["eligible_statement_ids"] == [source_id] and imported["can_reconcile"] is True
    assert imported["book_balance_scope"] == "bank_account"
    assert Decimal(str(imported["book_balance"])) == Decimal("132.71")
    assert _read(client, book, bank=b)["statement_ids"] == []
    assert not _read(client, book, "2026-04", bank=a)["statement_imported"]
    source = _get(client, book, f"/api/bank/statement/{source_id}")
    assert source["bank_account_id"] == a
    assert source["opening_balance"] is None and source["closing_balance"] == 141

    generated = _reconcile(client, book, a, source_id, period="2026-03")["id"]
    second_source = _statement(client, book, b, 222, 222, period="2026-03")
    confirmed = _reconcile(client, book, b, second_source, period="2026-03")["id"]
    result = _post(client, book, f"/api/bank/reconciliation/{confirmed}/confirm")
    assert result["status"] == "confirmed"
    before = _snapshot(db)
    for bank, rec, statement, status, amount, posted, items in (
        (a, generated, source_id, "balanced", 141, Decimal("132.71"), [8.29]),
        (b, confirmed, second_source, "confirmed", 222, Decimal("222"), []),
        (a, generated, source_id, "balanced", 141, Decimal("132.71"), [8.29]),
    ):
        current = _read(client, book, bank=bank)
        assert current["id"] == rec and current["exists"] is True
        assert current["bank_account_id"] == bank and current["statement_id"] == statement
        assert current["book_balance_scope"] == "bank_account"
        assert current["status"] == status and current["balanced"] is True
        assert current["statement_balance"] == amount
        assert Decimal(str(current["book_balance"])) == posted
        assert current["statement_imported"] is True and current["statement_ids"] == [statement]
        assert [item["amount"] for item in current["items"]] == items
        assert current["can_confirm"] is (status == "balanced")
    # With two distinct banks a GET may not silently select the first one.
    ambiguous = _read(client, book)
    assert ambiguous["requires_bank_account"] is True and ambiguous["bank_account_id"] is None
    assert ambiguous["exists"] is False and ambiguous["statement_ids"] == []
    assert ambiguous["book_balance"] is None and ambiguous["reason_code"] == "bank_account_required"
    assert _snapshot(db) == before


def test_unbound_historical_confirmation_is_never_presented_as_verified(client, db, fresh_tables):
    book = _new(client, "合成历史无原件状态账")
    bank = _bank(client, book, "LEGACY-UNBOUND")
    # Historical read specimen: exactly the old cached amounts and claimed
    # state, explicitly without the source required by modern writes. Never
    # invent a matching original to turn the old record into a verified balance.
    row = BankReconciliation(
        account_id=book["id"], bank_account_id=bank, period="2026-03", status="confirmed",
        book_balance_l4=Decimal("988.88"), statement_balance_l1=Decimal("141"),
        adjusted_book_l4=Decimal("988.88"), adjusted_statement_l4=Decimal("141"),
    )
    db.add(row)
    db.flush()
    row_id = row.id
    db.add(ReconciliationItem(reconciliation_id=row_id, item_type="bank_received_not_book",
                              amount_l2=Decimal("8.29"), direction="in"))
    db.commit()
    before = _snapshot(db)
    actual = _read(client, book, bank=bank)
    assert actual["exists"] is True and actual["id"] == row_id
    assert actual["legacy_status"] == "confirmed" and actual["status"] == "pending_review"
    assert actual["legacy_pending"] is True and actual["reason_code"] == "legacy_statement_unknown"
    assert actual["book_balance"] is None and actual["statement_balance"] is None
    assert actual["balanced"] is False and actual["can_confirm"] is False
    assert actual["statement_imported"] is False and actual["statement_ids"] == []
    db.expire_all()
    assert db.get(BankReconciliation, row_id).book_balance_l4 == Decimal("988.88")
    assert db.query(ReconciliationItem).filter_by(reconciliation_id=row_id).one().amount_l2 == Decimal("8.29")
    assert _snapshot(db) == before


def test_wrong_ledger_and_bad_period_are_not_empty_success(client, db, fresh_tables):
    owner = _new(client, "虚构银行原件账本")
    bank = _bank(client, owner, "TEST-A")
    other = _new(client, "虚构他账本")
    before = _snapshot(db)
    inaccessible = _scoped(client, "GET", URL, other,
                           params={"period": "2026-03", "bank_account_id": bank})
    assert inaccessible.status_code == 404, inaccessible.text
    assert inaccessible.json()["error"]["code"] == "BANK_ACCOUNT_NOT_FOUND"
    for period in ("2026-13", "0000-03"):
        malformed = _scoped(client, "GET", URL, owner, params={"period": period})
        assert malformed.status_code == 422, malformed.text
        assert malformed.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _snapshot(db) == before

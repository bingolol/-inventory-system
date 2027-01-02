"""The opening-bank preflight reads the same persisted facts as the formal command."""
import pytest

from commands.finance_commands import preview_opening_bank_binding
from errors import BusinessError, ErrorCode
from factories import api_create_bank_account
from helpers import get_entity_id
from tests.integration.test_bank_source_convergence import H, _bind, _ok, opening_payload
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_opening_correction_478 import reviewed_opening_payload


@pytest.mark.integration
def test_preview_formal_binding_and_exact_replay_share_verified_origin(client, db, fresh_tables):
    opening_id = get_entity_id(_ok(client, "/api/opening-balances",
                                   opening_payload("2026-01-01", "100.00")))
    bank_a, _ = api_create_bank_account(client, H, name="合成预演银行甲")
    bank_b, _ = api_create_bank_account(client, H, name="合成预演银行乙")
    parts = [
        {"bank_account_id": bank_a, "amount": "40.00"},
        {"bank_account_id": bank_b, "amount": "60.00"},
    ]
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    preview = preview_opening_bank_binding(db, 1, opening_id, parts)
    assert preview == {
        "opening_id": opening_id, "bank_items": parts,
        "bank_allocation_status": "pending", "idempotent_replay": False,
    }
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    with pytest.raises(BusinessError) as denied:
        preview_opening_bank_binding(
            db, 1, opening_id, [{**parts[0], "amount": "39.99"}, parts[1]])
    assert denied.value.code == ErrorCode.VALIDATION_ERROR
    assert "合计必须与银行期初总额严格相等" in denied.value.data["details"]
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

    # The actual user-facing write, not the preview, creates the exact allocation rows.
    actual = _bind(client, opening_id, parts)
    assert actual["opening_id"] == opening_id
    assert actual["bank_allocation_status"] == "allocated"
    assert [
        {"bank_account_id": row["bank_account_id"], "amount": row["amount"]}
        for row in actual["bank_items"]
    ] == parts
    assert all(row["allocation_id"] > 0 for row in actual["bank_items"])
    db.rollback()
    saved = _physical_snapshot(db.get_bind())
    replay = preview_opening_bank_binding(db, 1, opening_id, list(reversed(parts)))
    assert replay["idempotent_replay"] is True
    assert replay["bank_items"] == actual["bank_items"]
    assert replay["opening_id"] == actual["opening_id"]
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == saved
    with pytest.raises(BusinessError) as conflict:
        preview_opening_bank_binding(db, 1, opening_id, [
            {**parts[0], "amount": "50.00"}, {**parts[1], "amount": "50.00"},
        ])
    assert conflict.value.code == ErrorCode.DUPLICATE_ENTRY
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == saved


def _rebuilt_pending(client, db):
    from decimal import Decimal
    from models import OpeningBalance
    from models_finance import AccountMove

    old = get_entity_id(_ok(client, "/api/opening-balances", opening_payload("2026-07-01", "100.00")))
    active = get_entity_id(_ok(client, "/api/opening-balances",
        reviewed_opening_payload(client, opening_payload("2026-01-02", "200.00", force=True), headers=H)))
    a, _ = api_create_bank_account(client, H, name="合成重建甲")
    b, _ = api_create_bank_account(client, H, name="合成重建乙")
    assert db.get(OpeningBalance, old).is_reversed is True
    assert db.get(OpeningBalance, active).bank_balance_l1 == Decimal("200.00")
    original = db.query(AccountMove).filter_by(source_type="opening_balance", source_id=old,
                                                is_reversal=False).one()
    mirror = db.query(AccountMove).filter_by(reversed_entry_id=original.id).one()
    return old, active, a, b, original, mirror


def _assert_source_rejected(client, db, active, parts):
    # Historical import switches to a different guarded engine; prepare its own
    # actual login token before measuring the business operation's zero writes.
    from test_support.auth import test_auth_headers
    assert test_auth_headers(db=db)["Authorization"].startswith("Bearer ")
    before = _physical_snapshot(db.get_bind())
    with pytest.raises(BusinessError) as denied:
        preview_opening_bank_binding(db, 1, active, parts)
    assert denied.value.code == ErrorCode.OPENING_BALANCE_REBUILD_BLOCKED
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    out = client.get(f"/api/opening-balances/{active}", headers=H)
    assert out.status_code == 200
    assert out.json()["can_bind"] is False
    assert out.json()["bind_reason_code"] == "OPENING_BALANCE_REBUILD_BLOCKED"
    res = client.post(f"/api/opening-balances/{active}/bind-banks", headers=H,
                      json={"bank_items": parts})
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "OPENING_BALANCE_REBUILD_BLOCKED"
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before


@pytest.mark.integration
def test_exact_old_pending_mirror_allows_new_pending_binding(client, db, fresh_tables):
    from decimal import Decimal
    from datetime import date
    from services.bank_book_balance import read_bank_book_balances, read_bank_book_balances_for_opening_binding

    old, active, a, b, original, mirror = _rebuilt_pending(client, db)
    parts = [{"bank_account_id": a, "amount": "70.00"}, {"bank_account_id": b, "amount": "130.00"}]
    before = _physical_snapshot(db.get_bind())
    ordinary = read_bank_book_balances(db, 1, date.max)
    assert ordinary["status"] == "unknown" and ordinary["ledger_total"] == Decimal("200.00")
    actual = read_bank_book_balances_for_opening_binding(db, 1, active)
    assert actual["status"] == "known" and actual["bank_balances"] == {a: Decimal("0"), b: Decimal("0")}
    assert actual["ledger_total"] == Decimal("0")
    assert preview_opening_bank_binding(db, 1, active, parts)["bank_items"] == parts
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    bound = _bind(client, active, parts)
    assert len(bound["bank_items"]) == 2 and not bound["idempotent_replay"]
    db.expire_all()
    assert db.get(type(original), original.id).source_id == old
    assert db.get(type(mirror), mirror.id).reversed_entry_id == original.id


@pytest.mark.integration
@pytest.mark.parametrize("damage", ["wrong_day", "duplicate_original", "wrong_amount", "unknown_old", "foreign_line", "wrong_kind"])
def test_bad_old_pending_mirror_never_erases_unknown_history(client, db, fresh_tables, damage):
    from datetime import timedelta
    from decimal import Decimal
    from models import OpeningBalance
    from operation_result import EntityType
    from services.bank_book_balance import read_bank_book_balances_for_opening_binding

    old, active, a, b, original, mirror = _rebuilt_pending(client, db)
    if damage == "wrong_day":
        assert mirror.date_l1 == original.date_l1
        changes = [(mirror, {"date_l1": mirror.date_l1 + timedelta(days=1)})]
    elif damage == "duplicate_original":
        assert mirror.is_reversal is True and mirror.reversed_entry_id == original.id
        assert original.is_reversal is False
        changes = [(mirror, {"is_reversal": False, "reversed_entry_id": None})]
    elif damage == "wrong_amount":
        # Keep mirrored voucher internally balanced; change BOTH sides, so neither
        # overall debit/credit balance nor a reversed flag can hide the wrong amount.
        assert len(mirror.line_ids) == 2
        changes = [(line, {"debit_l2": Decimal("99.00")} if line.debit_l2 > 0
                    else {"credit_l2": Decimal("99.00")}) for line in mirror.line_ids]
    elif damage == "foreign_line":
        from models_finance import LedgerAccount
        from services.general_ledger_identity import get_existing_ledger_id
        from tests.integration.test_ledger_identity import _new, _scoped
        other = _new(client, "合成异账镜像")
        result = _scoped(client, "POST", "/api/opening-balances", other,
                         json=opening_payload("2026-03-01", "10.00"))
        assert result.status_code == 200, result.text
        foreign_ledger_id = get_existing_ledger_id(db, other["id"])
        assert foreign_ledger_id != original.ledger_id
        line = mirror.line_ids[0]
        code = db.get(LedgerAccount, line.ledger_account_id).code
        foreign_account = db.query(LedgerAccount).filter_by(ledger_id=foreign_ledger_id, code=code).one()
        changes = [(line, {"ledger_account_id":foreign_account.id})]
    elif damage == "wrong_kind":
        assert mirror.move_type == EntityType.REVERSE_ENTRY.value
        changes = [(mirror, {"move_type": "opening_balance"})]
    else:
        assert damage == "unknown_old"
        old_opening = db.get(OpeningBalance, old)
        assert old_opening.bank_allocation_status == "pending" and old_opening.is_reversed is True
        changes = [(old_opening, {"bank_allocation_status": None})]
    source_engine = db.get_bind()
    source_before = _physical_snapshot(source_engine)
    db.load_history(*changes)
    # Verify the copied physical corruption selected by every parameter, before
    # testing rejection. The original still has its actual pristine source.
    for row, fields in changes:
        persisted = db.get(type(row), row.id)
        assert all(getattr(persisted, field) == value for field, value in fields.items())
    assert _physical_snapshot(source_engine) == source_before
    assert read_bank_book_balances_for_opening_binding(db, 1, active)["status"] == "unknown"
    db.rollback()
    _assert_source_rejected(client, db, active,
                            [{"bank_account_id": a, "amount":"70.00"}, {"bank_account_id": b, "amount":"130.00"}])
    assert _physical_snapshot(source_engine) == source_before


@pytest.mark.integration
def test_other_bank_actual_nonzero_never_hidden_by_zero_caches(client, db, fresh_tables):
    from decimal import Decimal
    from models import BankAccount, OpeningBalance, OpeningBalanceBankAllocation
    from models_finance import AccountMove
    from services.bank_book_balance import read_bank_book_balances_for_opening_binding

    a, _ = api_create_bank_account(client, H, name="合成已占用甲")
    b, _ = api_create_bank_account(client, H, name="合成待分配乙")
    old = get_entity_id(_ok(client, "/api/opening-balances", opening_payload(
        "2026-07-01", "100.00", items=[{"bank_account_id": a, "amount":"100.00"}])))
    payload = opening_payload("2026-07-02", "200.00", force=True, items=[{"bank_account_id": b, "amount":"200.00"}])
    active = get_entity_id(_ok(client, "/api/opening-balances",
                              reviewed_opening_payload(client, payload, headers=H)))
    mirror = db.query(AccountMove).filter_by(source_type="opening_balance", source_id=old,
                                             is_reversal=True).one()
    new_allocations = db.query(OpeningBalanceBankAllocation).filter_by(opening_balance_id=active).all()
    # Explicit historical copy only: two original positive opening sources remain
    # in the book. One still has its real per-bank allocation, the other is pending.
    # No active production table or immutable original was altered.
    changes = [(line, None) for line in mirror.line_ids] + [(mirror, None)]
    changes += [(db.get(OpeningBalance, old), {"is_reversed":False}),
                (db.get(OpeningBalance, active), {"bank_allocation_status":"pending"})]
    changes += [(row, None) for row in new_allocations]
    changes += [(db.get(BankAccount, ident), {"balance_l4":Decimal("0.00")}) for ident in (a,b)]
    source_engine = db.get_bind()
    source_before = _physical_snapshot(source_engine)
    db.load_history(*changes)
    assert _physical_snapshot(source_engine) == source_before
    assert {row.id:row.balance_l4 for row in db.query(BankAccount)} == {a:Decimal("0"), b:Decimal("0")}
    actual = read_bank_book_balances_for_opening_binding(db, 1, active)
    assert actual["status"] == "known" and actual["bank_balances"] == {a:Decimal("100"), b:Decimal("0")}
    db.rollback()
    _assert_source_rejected(client, db, active, [{"bank_account_id":b, "amount":"200.00"}])
    assert _physical_snapshot(source_engine) == source_before


@pytest.mark.integration
def test_dirty_cache_is_writer_refusal_not_preview_balance_source(client, db, fresh_tables):
    from decimal import Decimal
    from models import BankAccount
    from services.bank_book_balance import read_bank_book_balances_for_opening_binding

    active = get_entity_id(_ok(client, "/api/opening-balances", opening_payload("2026-01-01","100.00")))
    bank, _ = api_create_bank_account(client, H, name="合成缓存不一致")
    source_engine = db.get_bind()
    source_before = _physical_snapshot(source_engine)
    db.load_history((db.get(BankAccount, bank), {"balance_l4":Decimal("7.00")}))
    assert db.get(BankAccount, bank).balance_l4 == Decimal("7.00")
    from test_support.auth import test_auth_headers
    assert test_auth_headers(db=db)["Authorization"].startswith("Bearer ")
    before = _physical_snapshot(db.get_bind())
    actual = read_bank_book_balances_for_opening_binding(db, 1, active)
    assert actual["status"] == "known" and actual["bank_balances"] == {bank:Decimal("0")}
    parts = [{"bank_account_id":bank, "amount":"100.00"}]
    assert preview_opening_bank_binding(db, 1, active, parts)["bank_items"] == parts
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    response = client.post(f"/api/opening-balances/{active}/bind-banks", headers=H, json={"bank_items":parts})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "OPENING_BALANCE_REBUILD_BLOCKED"
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    assert _physical_snapshot(source_engine) == source_before

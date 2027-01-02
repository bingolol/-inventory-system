"""The shared selector is an exact mapped, same-ledger read, not posting."""
from datetime import date

import pytest
from sqlalchemy.sql import Select

from enums import AccountMoveState
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, Ledger
from services.inventory_adjustment_source import SOURCE, reversal, voucher
from services.posted_voucher_selection import posted_voucher_selection
from tests.factories import ensure_default_account


def _move(db, ledger_id, source_id, state, *, original=None):
    # Intentionally construct precise historical rows in the isolated
    # fixture, including drafts and other-ledger IDs. No production posting
    # authorization is bypassed or claimed by this read-selector test.
    move = AccountMove(ledger_id=ledger_id, source_type=SOURCE, source_id=source_id,
                       state=state, move_type="entry", date_l1=date(2026, 6, 1),
                       is_reversal=original is not None,
                       reversed_entry_id=original.id if original is not None else None)
    db.add(move)
    db.flush()
    return move


@pytest.fixture
def scope(db):
    left = ensure_default_account(db, account_id=1, code="selector-left")
    right = ensure_default_account(db, account_id=2, code="selector-right")
    return tuple(db.query(Ledger).filter_by(account_uid=account.ledger_uid).one().id
                 for account in (left, right))


def test_posted_selector_real_mapping_and_scope_cannot_be_overwritten(db, scope):
    left, right = scope
    original = _move(db, left, 101, AccountMoveState.POSTED)
    _move(db, left, 101, AccountMoveState.DRAFT)
    _move(db, right, 101, AccountMoveState.POSTED)
    another = _move(db, left, 102, AccountMoveState.POSTED)
    selection = posted_voucher_selection(left)
    assert isinstance(selection, Select)
    assert selection.column_descriptions[0]["entity"] is AccountMove
    assert set(db.scalars(selection)) == {original, another}
    assert set(db.scalars(posted_voucher_selection(left, ids_only=True))) == {original.id, another.id}
    assert db.scalars(selection.filter_by(ledger_id=right)).all() == []
    assert db.scalars(selection.filter_by(state=AccountMoveState.DRAFT)).all() == []
    assert db.scalars(selection.filter_by(source_id=101)).one() is original


@pytest.mark.parametrize("ledger_id", [None, 0, -1, True, "1"])
def test_missing_or_unprocessed_ledger_identity_cannot_build_selection(ledger_id):
    with pytest.raises(BusinessError) as exc:
        posted_voucher_selection(ledger_id)
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert exc.value.data["field"] == "ledger_id"
    assert exc.value.data["field_label"] == "已核实的真实总账"


def test_inventory_voucher_and_reversal_keep_original_source_and_exact_pointer(db, scope):
    left, right = scope
    original = _move(db, left, 101, AccountMoveState.POSTED)
    other = _move(db, right, 101, AccountMoveState.POSTED)
    _move(db, left, 101, AccountMoveState.DRAFT)
    _move(db, left, 101, AccountMoveState.DRAFT, original=original)
    _move(db, right, 101, AccountMoveState.POSTED, original=other)
    assert voucher(db, left, 101, SOURCE) is original
    assert reversal(db, left, original) is None
    # Even the low-level reversal lookup cannot accept an original from a
    # different ledger and report that as absence of a reversal.
    with pytest.raises(BusinessError) as exc:
        reversal(db, left, other)
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    valid = _move(db, left, 101, AccountMoveState.POSTED, original=original)
    assert reversal(db, left, original) is valid
    _move(db, left, 101, AccountMoveState.POSTED, original=original)
    with pytest.raises(BusinessError) as exc:
        reversal(db, left, original)
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    _move(db, left, 101, AccountMoveState.POSTED)
    with pytest.raises(BusinessError) as exc:
        voucher(db, left, 101, SOURCE)
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert voucher(db, left, 999, SOURCE, required=False) is None

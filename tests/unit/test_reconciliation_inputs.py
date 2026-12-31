"""Only explicit revisions may upgrade old reconciliation evidence."""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services.reconciliation_inputs import current_inputs, digest, freeze_inputs, original_seed


def test_old_seed_may_be_revised_but_cannot_authorize_confirmation():
    seed = [{"item_type": "book_paid_not_bank", "amount": "10.00"}]
    row = SimpleNamespace(seed_payload=seed, seed_fingerprint=digest(seed))
    assert original_seed(row) == seed
    assert not current_inputs(None, row)
    row.seed_payload = None
    assert original_seed(row) is None
    row.seed_fingerprint = digest([])
    assert original_seed(row) == []
    assert not current_inputs(None, row)


@pytest.mark.parametrize("field, value", [
    ("id", 9), ("transaction_type", "outflow"), ("is_reversed", True),
    ("transaction_date_l1", datetime(2026, 8, 15)), ("source_id", 7),
    ("account_id", 2), ("bank_account_id", 4), ("amount_l1", Decimal("13.01")),
])
def test_snapshot_tracks_individual_source_facts(field, value):
    tx = SimpleNamespace(id=1, transaction_type="inflow", amount_l1=Decimal("13.00"),
                         source_type="bank_entry", source_id=1, is_reversed=False,
                         transaction_date_l1=datetime(2026, 8, 14), account_id=1, bank_account_id=3)
    before = freeze_inputs([], [tx])
    assert before == freeze_inputs([], [tx])
    setattr(tx, field, value)
    assert before != freeze_inputs([], [tx])

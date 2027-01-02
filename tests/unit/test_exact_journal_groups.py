"""Exact group identity including repeated accounts, amounts and known zero lines."""
from decimal import Decimal

import pytest

from commands.impact_journal import _exact_journal_groups
from errors import BusinessError, ErrorCode

D = Decimal


def test_count_groups_separately_even_same_account_same_partner():
    layout = [(12, 4, "expense"), (12, 4, "expense"), (12, 4, "expense"),
              (12, 4, "expense"), (13, None, None), (14, None, None)]
    amounts = [("1.00", "0"), ("1", "0"), ("2", "0"),
               ("0", "0"), ("0", "4"), ("0", "0")]
    counts, groups, zero = _exact_journal_groups([a for a, _, _ in layout], layout, amounts)
    assert counts == {12: 4, 13: 1, 14: 1}
    assert groups == {
        (12, 4, "expense", D("1"), D("0")): 2,
        (12, 4, "expense", D("2"), D("0")): 1,
        (12, 4, "expense", D("0"), D("0")): 1,
        (13, None, None, D("0"), D("4")): 1,
        (14, None, None, D("0"), D("0")): 1,
    }
    assert zero == frozenset({14})


@pytest.mark.parametrize("amounts,zero", [
    (None, None),
    ([("1", "0")], None),
    ([(None, "0"), ("0", "1")], None),
    ([("1.001", "0"), ("0", "1")], None),
    ([("NaN", "0"), ("0", "1")], None),
    ([("1", "0"), ("0", "1")], frozenset({12})),
])
def test_incomplete_or_inconsistent_exact_amounts_are_not_a_permit(amounts, zero):
    layout = [(12, None, None), (13, None, None)]
    with pytest.raises(BusinessError) as exc:
        _exact_journal_groups([12, 13], layout, amounts, zero)
    assert exc.value.code == ErrorCode.DATA_INTEGRITY_ERROR

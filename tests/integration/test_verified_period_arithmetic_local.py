from datetime import date
from decimal import Decimal as D

from crud.reconciliation_period import _VerifiedMovement as Movement, _period_totals


def test_period_arithmetic_preserves_decimal_and_bounds():
    start, stop = date(2026, 9, 1), date(2026, 9, 16)
    rows = [Movement(date(2026, 8, 27), D('113.12'), False),
            Movement(date(2026, 8, 31), D('0.02'), True),
            Movement(start, D('0.10'), False),
            Movement(date(2026, 9, 15), D('40.10'), True),
            Movement(stop, D('20.00'), True)]
    assert tuple(_period_totals(rows, start, stop).values()) == (D('113.10'), D('0.10'), D('40.10'), D('73.10'))


def test_unknown_totals_are_not_zeros():
    start = date(2026, 9, 1)
    for unknown in (None, []):
        assert tuple(_period_totals(unknown, start, start).values()) == (None,) * 4

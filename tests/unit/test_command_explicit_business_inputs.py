"""Do not infer the source state or a child's actual reversal result."""
import pytest

from commands.cash_commands import ReverseExpenseSource
from commands.orders._order import ConfirmSuspendedOrder
from enums import OrderStatus


def test_expense_reversal_requires_the_parent_result_even_when_empty():
    fields = dict(account_id=1, operator="user", expense_id=17)
    with pytest.raises(TypeError, match="reversed_ids"):
        ReverseExpenseSource(**fields)
    assert ReverseExpenseSource(**fields, reversed_ids=()).reversed_ids == ()
    assert ReverseExpenseSource(**fields, reversed_ids=(24,)).reversed_ids == (24,)


def test_order_confirmation_requires_the_actual_expected_source_state():
    fields = dict(account_id=1, operator="user", order_type="sale", order_id=17)
    with pytest.raises(TypeError, match="expected_state"):
        ConfirmSuspendedOrder(**fields)
    for state in (OrderStatus.PENDING, OrderStatus.SUSPENDED):
        assert ConfirmSuspendedOrder(**fields, expected_state=state).expected_state == state

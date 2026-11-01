"""#148 付款借方科目单一判定：过账引擎与 MCP 会计提示共用同一 resolver。

护栏前形态：mcp_server/tools.py 另抄一份 {"expense": "2202", "purchase": "2202",
"salary": "2211"} 映射表，与 commands/cash_commands.py 的 if/elif 判定各走各的。
"""
from types import SimpleNamespace

import pytest

from account_codes import ACCOUNTS_PAYABLE, OTHER_PAYABLES, PAYROLL_PAYABLE
from finance_integration import (
    PAYMENT_DEBIT_ACCOUNT_DEFAULT,
    PAYMENT_TYPE_DEBIT_ACCOUNT_MAP,
    PAYMENT_TYPE_VALUES,
    resolve_payment_debit_account,
)

PRIVATE = SimpleNamespace(payment_method="private_advance")
COMPANY = SimpleNamespace(payment_method="company")


def test_map_covers_every_payment_type_value():
    unmapped = {value for value in PAYMENT_TYPE_VALUES
                if value not in PAYMENT_TYPE_DEBIT_ACCOUNT_MAP and value != "tax"}

    assert not unmapped, f"付款类型缺借方科目映射: {sorted(unmapped)}"


@pytest.mark.parametrize("payment_type,expected", [
    ("expense", ACCOUNTS_PAYABLE),
    ("purchase", ACCOUNTS_PAYABLE),
    ("salary", PAYROLL_PAYABLE),
])
def test_company_payment_debit_by_type(payment_type, expected):
    assert resolve_payment_debit_account(payment_type) == expected


def test_tax_payment_has_no_single_debit_account():
    """缴税借方按申报快照派生应交税费明细行，不能落一个笼统科目。"""
    assert resolve_payment_debit_account("tax") is None


@pytest.mark.parametrize("related,expected", [
    (COMPANY, ACCOUNTS_PAYABLE),
    (PRIVATE, OTHER_PAYABLES),
])
def test_private_advance_expense_clears_other_payables(related, expected):
    assert resolve_payment_debit_account("expense", expense=related) == expected


def test_private_advance_purchase_clears_other_payables():
    assert resolve_payment_debit_account("purchase", purchase_order=PRIVATE) == OTHER_PAYABLES


def test_allocation_payment_debits_each_payable():
    assert resolve_payment_debit_account("expense", has_allocations=True,
                                        expense=PRIVATE) == ACCOUNTS_PAYABLE


def test_unmapped_payment_type_falls_back_to_payable_default():
    assert resolve_payment_debit_account("unknown_type") == PAYMENT_DEBIT_ACCOUNT_DEFAULT

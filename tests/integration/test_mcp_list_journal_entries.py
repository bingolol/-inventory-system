"""MCP 查凭证分录回归：分录行只存 ledger_account_id，科目编码要从 LedgerAccount 映射。

曾因直接读 AccountMoveLine.account_code 抛 AttributeError，只要查到带分录的凭证就失败。
"""
import pytest

from helpers import get_account_id


@pytest.fixture
def mcp(client, db):
    """选中默认账本，返回 (tools 模块, 集成层 db 会话)。"""
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def test_list_journal_entries_maps_account_code(mcp):
    tools, _db = mcp
    tools.create_expense({
        "category": "办公用品",
        "functional_category": "管理费用",
        "amount": 100,
        "expense_date": "2026-06-01",
        "payment_method": "company",
    })

    result = tools.list_journal_entries({})

    assert result["ok"] is True
    entries = result["entries"]
    assert entries, "应查到刚录入的费用凭证"

    lines = [line for entry in entries for line in entry["lines"]]
    assert lines, "凭证应带分录行"
    for line in lines:
        assert isinstance(line["account_code"], str)
        assert isinstance(line["account_name"], str)
    assert any(line["account_code"] for line in lines), "分录应带出真实科目编码"


def test_list_journal_entries_filters_by_move_type(mcp):
    tools, _db = mcp
    tools.create_expense({
        "category": "水电",
        "functional_category": "管理费用",
        "amount": 50,
        "expense_date": "2026-06-02",
        "payment_method": "company",
    })

    matched = tools.list_journal_entries({"move_type": "expense"})
    unmatched = tools.list_journal_entries({"move_type": "sale_order"})

    assert matched["ok"] is True
    assert all(entry["move_type"] == "expense" for entry in matched["entries"])
    assert unmatched["ok"] is True
    assert all(entry["move_type"] == "sale_order" for entry in unmatched["entries"])

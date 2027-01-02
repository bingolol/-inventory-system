"""MCP tools/list 的日期参数契约：一律 format: date，不再声明 date-time。

#445：日期参数契约是 YYYY-MM-DD，schema 里声明 date-time 会让助手和按 format
校验的客户端送完整时刻。带时区的时刻仍由入口归一化按北京时间取日期，那是兼容，
不写在 schema 里。这里跑真实 stdio 服务，防止派生自 Pydantic 的 schema 回潮。
"""
import asyncio
from contextlib import closing
import json
import sqlite3
from datetime import date, datetime
from pathlib import Path
import sys

from jsonschema import Draft202012Validator, FormatChecker
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from errors import BusinessError
from schemas.finance import VATDeclarationOut
from services.finance_entry import build_vat_declaration
from test_support.runtime import OwnedTestWorkspace
from workspace import workspace_db_path


# (工具名, schema 内路径, 是否可空)：11 个业务日期字段 + 同形的无票销售到账日
DATE_FIELDS = (
    ("create_receipt", ("properties", "receipt_date"), False),
    ("create_payment", ("properties", "payment_date"), False),
    ("create_expense", ("properties", "expense_date"), False),
    ("create_no_invoice_purchase", ("properties", "business_date"), False),
    ("create_no_invoice_sale", ("properties", "business_date"), False),
    ("create_no_invoice_sale_with_receipt", ("properties", "receipt_date"), False),
    ("create_no_invoice_sale_with_receipt",
     ("$defs", "_UnpaidSale", "properties", "business_date"), False),
    ("create_bank_transaction", ("properties", "transaction_date"), False),
    ("declare_vat", ("properties", "declared_at"), True),
    ("declare_surcharge", ("properties", "declared_at"), True),
    ("declare_income_tax", ("properties", "declared_at"), True),
    ("decide_report_warning", ("properties", "decided_at"), True),
    ("apply_receivable_reconciliation",
     ("$defs", "ReconciliationConfirmation", "properties", "confirmed_at"), False),
)


def _live_tool_schemas():
    async def inspect():
        # Public tools/list is supported before login. Use a real owned *empty*
        # workspace and keep the child anonymous; do not manufacture a ledger or
        # token just to pass the server's normal workspace check.
        with OwnedTestWorkspace() as work:
            env = work.environment()
            env.update({"INVENTORY_MCP_ACCESS_TOKEN": "", "INVENTORY_MCP_PAIRING_ID": "", "PYTHONUTF8": "1"})
            params = StdioServerParameters(
                command=sys.executable, args=["-B", "-m", "mcp_server.server"],
                cwd=str(Path(__file__).resolve().parents[2]), env=env,
            )
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    initialized = await session.initialize()
                    assert initialized.serverInfo.name == "inventory-mcp"
                    tools = (await session.list_tools()).tools
                    schemas = {tool.name: tool.inputSchema for tool in tools}
                    assert schemas and len(schemas) == len(tools)

                    # Listing the contract is public, but discovering actual
                    # business context may not silently authenticate an empty host.
                    denied = await session.call_tool("get_connection_context", {})
                    assert denied.isError
                    error = json.loads(denied.content[0].text)
                    assert error["error"]["code"] == "AUTH_REQUIRED"
            # The real subprocess may initialize schema, but must not create
            # a user, account, GL posting or business operation for schema inspection.
            path = Path(workspace_db_path(work.root))
            assert path.is_file() and path.parent == work.root
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("SELECT count(*) FROM accounts").fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM users").fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM user_tokens").fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM account_moves").fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM operation_logs").fetchone() == (0,)
            return schemas

    return asyncio.run(inspect())


def _at(schema, path):
    for key in path:
        schema = schema[key]
    return schema


def test_stdio_calendar_contract():
    tools = _live_tool_schemas()
    formats = FormatChecker()

    for tool, path, nullable in DATE_FIELDS:
        prop = _at(tools[tool], path)
        if nullable:
            assert prop["anyOf"] == [{"type": "string", "format": "date"},
                                     {"type": "null"}], (tool, path, prop)
        else:
            assert prop["format"] == "date", (tool, path, prop)
            assert prop["type"] == "string", (tool, path, prop)
        check = Draft202012Validator(prop, format_checker=formats)
        for val in ("2024-02-29", "2026-06-05"):
            assert check.is_valid(val), (tool, path, val)
        # 契约只说日期：时刻写法不再是被鼓励的合法输入
        for val in ("2026-06-05T17:05:01Z", "2026-06-06T01:05:01+08:00"):
            assert not check.is_valid(val), (tool, path, val)
        for val in ("2026-02-29", "2026-04-31", "20260605", "1797367200", 1797367200, ""):
            assert not check.is_valid(val), (tool, path, val)
        assert check.is_valid(None) == nullable


def test_no_tool_declares_date_time():
    """所有工具的 inputSchema 不得再出现 format: date-time；新增日期字段同样按日期声明。"""

    def walk(node):
        if isinstance(node, dict):
            if node.get("format") == "date-time":
                return [node]
            found = []
            for value in node.values():
                found.extend(walk(value))
            return found
        if isinstance(node, list):
            found = []
            for value in node:
                found.extend(walk(value))
            return found
        return []

    offenders = {name: walk(schema) for name, schema in _live_tool_schemas().items()}
    assert {name: hits for name, hits in offenders.items() if hits} == {}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("2024-02-29", date(2024, 2, 29)),
        # 入口归一化仍在：带时区的时刻按北京时间取日期
        ("2026-06-05T17:05:01Z", date(2026, 6, 6)),
    ],
)
def test_vat_calendar_and_empty(value, expected):
    inputs = {"period": "2026-Q2"}
    assert build_vat_declaration(inputs).declared_at is None
    assert build_vat_declaration({**inputs, "declared_at": value}).declared_at == expected


@pytest.mark.parametrize("bad", ["1797367200", "20260605", 1797367200, "", "2026-02-29"])
def test_vat_bad_values_do_not_enter_write_model(bad):
    with pytest.raises(BusinessError):
        build_vat_declaration({"period": "2026-Q2", "declared_at": bad})


def test_vat_date_readback_model_handles_legacy_values():
    history = datetime(2026, 6, 5, 17, 5, 1)
    data = {
        "id": 1, "period": "2026-Q2", "taxpayer_type": "small_scale",
        "period_start": "2026-04-01", "period_end": "2026-06-30",
        "snapshot_at": history, "created_at": history,
    }
    assert VATDeclarationOut(**data, declared_at=history).declared_at == history
    assert VATDeclarationOut(**data, declared_at=None).declared_at is None

"""Validate real MCP tools/list with a strict date/date-time format checker."""
import asyncio
from datetime import datetime
from pathlib import Path
import sys

from jsonschema import Draft202012Validator, FormatChecker
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from errors import BusinessError
from schemas.finance import VATDeclarationOut
from services.finance_entry import build_vat_declaration


def test_stdio_calendar_contract(tmp_path):
    async def inspect():
        params = StdioServerParameters(
            command=sys.executable, args=["-B", "-m", "mcp_server.server"],
            cwd=str(Path(__file__).resolve().parents[2]),
            env={"INVENTORY_WORKSPACE": str(tmp_path), "PYTHONUTF8": "1"},
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                return {tool.name: tool.inputSchema for tool in (await session.list_tools()).tools}

    formats = FormatChecker()

    @formats.checks("date-time", raises=ValueError)
    def has_calendar_time(value):
        if not isinstance(value, str):
            return True
        return "T" in value.upper() and datetime.fromisoformat(value.upper()).tzinfo is not None

    tools = asyncio.run(inspect())
    for tool, field, nullable in (
        ("create_receipt", "receipt_date", False),
        ("create_bank_transaction", "transaction_date", False),
        ("declare_vat", "declared_at", True),
    ):
        schema = tools[tool]
        assert (field not in schema["required"]) == nullable
        prop = schema["properties"][field]
        assert [item.get("format", item["type"]) for item in prop["anyOf"]] == (
            ["date", "date-time"] + (["null"] if nullable else [])
        )
        check = Draft202012Validator(prop, format_checker=formats)
        for val in ("2024-02-29", "2026-06-05T17:05:01Z", "2026-06-06T01:05:01+08:00"):
            assert check.is_valid(val), (tool, val)
        for val in ("2026-02-29", "2026-04-31", "20260605", "1797367200", 1797367200, ""):
            assert not check.is_valid(val), (tool, val)
        assert check.is_valid(None) == nullable


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("2024-02-29", datetime(2024, 2, 29)),
        ("2026-06-05T17:05:01Z", datetime(2026, 6, 6, 1, 5, 1)),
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

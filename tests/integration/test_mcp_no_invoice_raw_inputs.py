"""MCP 无票销售：先查原始类型，不得把 True 记成第一条记录，或把日期误当秒数。"""
import asyncio
import json
from copy import deepcopy
from datetime import date
from unittest.mock import patch

import pytest

from mcp_server import account_context, server, tools


@pytest.fixture
def bound_mcp(db, monkeypatch):
    """真实合成登录及选账，避免授权闸先于本测试验证的参数闸拒绝。"""
    from helpers import get_account_id
    from test_support.auth import test_auth_headers as authenticated_test_headers

    aid = get_account_id()
    auth = authenticated_test_headers(account_id=aid, db=db)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", auth["Authorization"].removeprefix("Bearer "))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    context = tools.get_connection_context({})
    assert context["current_account"] is None
    book = next(row for row in context["accounts"] if row["id"] == aid)
    selected = tools.set_current_account({
        "account_id": aid,
        "instance_id": context["identity"]["instance_id"],
        "ledger_uid": book["ledger_uid"],
    })
    assert selected["current_account"]["ledger_uid"] == book["ledger_uid"]


def _sale():
    return {
        "customer_id": 1, "business_date": "2026-12-15", "payment_status": "unpaid",
        "items": [{"product_id": 1, "quantity": 1, "gross_unit_price": "220.00"}],
        "idempotency_key": "isolated-raw-input",
    }


def _receipt():
    return {"sale": _sale(), "bank_account_id": 1, "receipt_date": "2026-12-15", "amount": "220.00"}


def _reject(arguments, *, atomic):
    name = "create_no_invoice_sale_with_receipt" if atomic else "create_no_invoice_sale"
    # 无论预演还是正式请求，入参错误都应在触及命令（包括申请卡）前返回。
    with patch.object(tools, "_preflight_no_invoice_receipt") as preflight, \
            patch.object(tools, "_no_invoice_command") as write, \
            patch.object(tools.tool_dispatcher, "run_commands") as trial, \
            patch.object(tools.tool_dispatcher, "execute_command") as execute:
        result = asyncio.run(server.call_tool(name, deepcopy(arguments)))
        for step in (preflight, write, trial, execute):
            step.assert_not_called()
    assert result.isError
    response = json.loads(result.content[0].text)
    assert not response["ok"] and "confirm_token" not in response
    error = response["error"]
    assert error["code"] == "VALIDATION_ERROR"
    return {item["field"] for item in error["data"]["fields"]}


def test_raw_integers_rejected_in_preview_and_write(bound_mcp):
    for bad in (True, False, 0, -1, 1.0, "1", 1.4):
        for dry_run in (True, False):
            req = _receipt()
            req["sale"]["customer_id"] = req["bank_account_id"] = bad
            req["sale"]["items"][0].update(product_id=bad, quantity=bad)
            assert _reject(dict(req, dry_run=dry_run), atomic=True) == {
                "sale.customer_id", "bank_account_id", "sale.items.0.product_id", "sale.items.0.quantity",
            }
            assert _reject(dict(req["sale"], dry_run=dry_run), atomic=False) == {
                "customer_id", "items.0.product_id", "items.0.quantity",
            }


def test_bad_days_and_missing_fields_reported_together(bound_mcp):
    for bad in ("20260229", "2026-02-29", "1", 20261215, True, "9999-12-31T23:00:00Z"):
        req = _receipt()
        req["sale"]["business_date"] = req["receipt_date"] = bad
        req["sale"]["items"].append({"quantity": True})
        del req["amount"]
        assert _reject(req, atomic=True) == {
            "sale.business_date", "receipt_date", "sale.items.1.quantity",
            "sale.items.1.product_id", "sale.items.1.gross_unit_price", "amount",
        }
        assert _reject(req["sale"], atomic=False) == {
            "business_date", "items.1.quantity", "items.1.product_id", "items.1.gross_unit_price",
        }


def test_business_clock_keeps_original_request():
    for raw, expected in (
        ("20261215", date(2026, 12, 15)),
        ("2026-12-15", date(2026, 12, 15)),
        ("2026-12-15 17:01:02", date(2026, 12, 15)),
        ("2026-12-15T23:30:00+08:00", date(2026, 12, 15)),
        ("2026-12-15T16:05:01Z", date(2026, 12, 16)),
    ):
        req = _receipt()
        req["sale"]["business_date"] = req["receipt_date"] = raw
        before = deepcopy(req)
        prepared = tools._prepare_no_invoice_receipt(dict(req, dry_run=True))
        assert prepared["data"].sale.business_date == prepared["data"].receipt_date == expected
        assert req == prepared["request"] == before
        del req["sale"]["customer_id"]  # 普通应收仍允许散客
        simple = tools._create_no_invoice_sale_prepare(dict(req["sale"], dry_run=True))
        assert simple["data"].business_date == expected and simple["data"].customer_id is None
        assert simple["request"]["business_date"] == raw

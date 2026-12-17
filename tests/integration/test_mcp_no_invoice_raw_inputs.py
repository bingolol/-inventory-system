"""MCP 无票销售：先查原始类型，不得把 True 记成第一条记录，或把日期误当秒数。"""
import asyncio
import json
from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

from mcp_server import server, tools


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


def test_raw_integers_rejected_in_preview_and_write():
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


def test_bad_days_and_missing_fields_reported_together():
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
        ("20261215", datetime(2026, 12, 15)),
        ("2026-12-15", datetime(2026, 12, 15)),
        ("2026-12-15 17:01:02", datetime(2026, 12, 15, 17, 1, 2)),
        ("2026-12-15T23:30:00+08:00", datetime(2026, 12, 15, 23, 30)),
        ("2026-12-15T16:05:01Z", datetime(2026, 12, 16, 0, 5, 1)),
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

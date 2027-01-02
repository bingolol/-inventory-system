"""MCP 协议层回归：经 SDK 的请求处理器调用工具，与真实会话走同一入口。

直调 tools.<处理函数> 会绕过 SDK 在工具之前执行的环节。不可逆工具的确认令牌
不在工具契约里，这条路径只有从协议入口调用才测得到。
"""
import asyncio
import dataclasses
import json
import re
import time
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from mcp import types

import enums
import models
from commands.confirmation import IRREVERSIBLE_COMMANDS
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401

ERROR_KEYS = {"code", "message", "action", "action_data", "data", "ai_instruction"}


@pytest.fixture(autouse=True)
def _no_auto_confirm():
    """本文件验证确认闸在协议层的表现，必须让闸真的拦下来。"""
    from commands import confirmation

    token = confirmation._auto_confirm.set(False)
    try:
        yield
    finally:
        confirmation._auto_confirm.reset(token)


@pytest.fixture
def mcp(client, authenticated_cash_mcp, db):
    from mcp_server import tools

    # Reuse the actual isolated host login. Its per-case login counter starts
    # empty for each freshly installed synthetic database; auth is not bypassed.
    assert tools.get_connection_context({})["current_account"] is None
    _select_book(tools, get_account_id())
    yield tools, db


def _select_book(tools, aid):
    context = tools.get_connection_context({})
    book = next(row for row in context["accounts"] if row["id"] == aid)
    selected = tools.set_current_account({
        "account_id": aid,
        "instance_id": context["identity"]["instance_id"],
        "ledger_uid": book["ledger_uid"],
    })
    assert selected["current_account"]["ledger_uid"] == book["ledger_uid"]
    assert selected["current_account"]["id"] == aid
    return book


@pytest.fixture
def approve_card(client, mcp):
    """Human approval goes through the production HTTP authority and scoped card API."""
    tools, _ = mcp
    import os

    def approve(token):
        context = tools.get_connection_context({})
        book = context["current_account"]
        assert book is not None
        headers = {
            **make_headers(account_id=book["id"]),
            "Authorization": "Bearer " + os.environ["INVENTORY_MCP_ACCESS_TOKEN"],
            "X-Ledger-UID": book["ledger_uid"],
        }
        response = client.post(f"/api/confirm/{token}", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "approved"
        return True

    return approve


def _other_book(client, tools):
    """Create a real second, authorized company ledger and select its discovered UID."""
    response = client.post("/api/accounts", headers=make_headers(account_id=get_account_id()), json={
        "name": "另一个账本", "type": "company", "code": "proto-other",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert response.status_code == 200, response.text
    other = response.json()
    assert other["id"] != get_account_id()
    selected = _select_book(tools, other["id"])
    assert selected["ledger_uid"] == other["ledger_uid"]
    return selected


def _call(name, arguments):
    """从 SDK 的请求处理器进入，等价于 AI 客户端发来一次 tools/call。"""
    from mcp_server.server import server

    handler = server.request_handlers[types.CallToolRequest]
    result = asyncio.run(handler(types.CallToolRequest(
        params=types.CallToolRequestParams(name=name, arguments=arguments))))
    return getattr(result, "root", result)


def _payload(result):
    return json.loads(result.content[0].text)


def _expense_args(**overrides):
    return {
        "category": enums.EXPENSE_CATEGORIES[0],
        "functional_category": enums.EXPENSE_FUNCTIONAL_CATEGORIES[0],
        "amount": 100, "expense_date": "2026-06-03", "payment_method": "company",
        **overrides,
    }


class Test确认令牌走协议层:
    def _product_id(self, db, sku):
        db.expire_all()
        return db.query(models.Product).filter(models.Product.sku == sku).first().id

    def test_已批准的不可逆工具带令牌重试能真正执行(self, mcp, approve_card):
        """delete_product 的契约禁止额外字段：令牌必须能穿过协议层到达工具。"""
        tools, db = mcp
        tools.add_product({"name": "协议层样例", "sku": "PROTO-01", "category": "商品",
                           "unit": "个", "track_inventory": False})
        product_id = self._product_id(db, "PROTO-01")
        template = next(t for t in tools.TOOL_TEMPLATES if t["name"] == "delete_product")
        assert template["inputSchema"].get("additionalProperties") is False

        first = _call("delete_product", {"product_id": product_id})
        assert first.isError is False, first
        token = _payload(first)["confirm_token"]
        assert _payload(first)["status"] == "pending_confirmation"

        assert approve_card(token) is True
        done = _call("delete_product", {"product_id": product_id, "confirm_token": token})
        assert done.isError is False, done
        assert _payload(done)["ok"] is True

        db.expire_all()
        assert db.query(models.Product).filter(models.Product.id == product_id).first() is None

    def test_未批准时带令牌重试仍是待确认且不执行(self, mcp):
        tools, db = mcp
        tools.add_product({"name": "协议层样例", "sku": "PROTO-02", "category": "商品",
                           "unit": "个", "track_inventory": False})
        product_id = self._product_id(db, "PROTO-02")
        token = _payload(_call("delete_product", {"product_id": product_id}))["confirm_token"]

        again = _call("delete_product", {"product_id": product_id, "confirm_token": token})

        assert _payload(again)["status"] == "pending_confirmation"
        db.expire_all()
        assert db.query(models.Product).filter(models.Product.id == product_id).first() is not None


class Test入参错误走六段式协议:
    def test_缺必填参数返回结构化错误而不是原始字符串(self, mcp):
        result = _call("create_expense", {"category": enums.EXPENSE_CATEGORIES[0], "amount": 100})

        assert result.isError is True
        error = _payload(result)["error"]
        assert isinstance(error, dict) and set(error) == ERROR_KEYS, error
        assert error["ai_instruction"]

    def test_非法枚举的报错带出合法值(self, mcp):
        result = _call("create_expense", _expense_args(functional_category="营业成本"))

        assert result.isError is True
        error = _payload(result)["error"]
        assert set(error) == ERROR_KEYS, error
        for value in enums.EXPENSE_FUNCTIONAL_CATEGORIES:
            assert value in error["message"]

    def test_报表契约参数不合法时带出字段路径(self, mcp):
        result = _call("get_number_trace", {})

        assert result.isError is True
        error = _payload(result)["error"]
        assert set(error) == ERROR_KEYS, error
        assert error["code"] == "REPORT_CONTRACT_INVALID"
        assert {item["field"] for item in error["data"]["fields"]} == {"statement", "line"}

    def test_票面草稿字段不合法时带出字段路径(self, mcp):
        result = _call("update_invoice_intake", {"intake_id": 1, "direction": "sideways"})

        assert result.isError is True
        error = _payload(result)["error"]
        assert set(error) == ERROR_KEYS, error
        assert error["code"] == "INTAKE_PARAMETERS_INVALID"
        assert error["data"]["fields"][0]["field"] == "direction"


class Test收款核销对象:
    def test_销售单不存在时收款被拒且不落库(self, mcp):
        """核销对象必须查得回原表：预演与正式执行同判据。"""
        tools, db = mcp
        args = {"sale_order_id": 999999, "amount": 100,
                "receipt_method": "company", "receipt_date": "2026-06-05"}

        with pytest.raises(BusinessError) as raised:
            tools.create_receipt(args)
        assert raised.value.code is ErrorCode.ORDER_NOT_FOUND
        with pytest.raises(BusinessError) as previewed:
            tools.create_receipt({**args, "dry_run": True})
        assert previewed.value.code is ErrorCode.ORDER_NOT_FOUND

        result = _call("create_receipt", args)
        assert result.isError is True
        assert _payload(result)["error"]["code"] == "ORDER_NOT_FOUND"

        db.expire_all()
        assert db.query(models.Receipt).count() == 0


def _create_expense(tools):
    return tools.create_expense(_expense_args(description="确认摘要样例"))["result"]["entity_id"]


def _bare_command(cls):
    """按字段类型给最小样例值，构造一条只用来渲染摘要的命令。

    带默认值的字段也照样填：编号字段常以 0 或 None 作默认，留着会渲染成 #0 或 #?。
    """
    values = {}
    for item in dataclasses.fields(cls):
        if item.name in ("account_id", "operator", "confirm_token"):
            continue
        annotation = str(item.type)
        if re.search(r"\bint\b", annotation):
            values[item.name] = 7
        elif "str" in annotation:
            values[item.name] = "x"
        elif "bool" in annotation:
            values[item.name] = False
        else:
            values[item.name] = SimpleNamespace()
    return cls(account_id=1, operator="ai", **values)


def _summary_business_rows(db):
    """Physical source rows; creating a confirmation card must not post business."""
    from models_finance import AccountMove, AccountMoveLine
    models_to_check = (models.Product, models.Inventory, models.StockMove, models.SaleOrder,
                       models.SaleItem, models.Invoice, models.InvoiceItem,
                       models.BankTransaction, models.Receipt, models.Payment,
                       AccountMove, AccountMoveLine, models.OperationLog)
    db.expire_all()
    return tuple(sorted(map(repr, db.execute(model.__table__.select()).all()))
                 for model in models_to_check)


def _actual_summary_case(name, mcp, client, approve, check_final_card=None):
    from factories import api_create_product, api_create_customer
    from os import environ
    tools, db = mcp
    aid = get_account_id()
    book = tools.get_connection_context({})["current_account"]
    headers = {**make_headers(account_id=aid),
               "Authorization": "Bearer " + environ["INVENTORY_MCP_ACCESS_TOKEN"],
               "X-Ledger-UID": book["ledger_uid"]}

    def post(path, payload):
        response = client.post(path, headers=headers, json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    def card(tool, args):
        before = _summary_business_rows(db)
        result = _call(tool, args)
        assert result.isError is False, result
        pending = _payload(result)
        assert pending["status"] == "pending_confirmation", pending
        assert _summary_business_rows(db) == before
        return pending

    if name in ("AdjustInventory", "ApproveInventoryAdjustment", "ReverseInventoryAdjustment"):
        product_id, _ = api_create_product(client, headers, track_inventory=True)
        # Start from real opening inventory, not a fabricated existing balance.
        post("/api/opening-balances", {
            "date": "2026-06-01", "cash_balance": "0", "bank_balance": "0",
            "accounts_receivable": "0", "inventory_value": "300.00",
            "fixed_assets_original": "0", "accumulated_depreciation": "0",
            "intangible_assets_original": "0", "accumulated_amortization": "0",
            "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
            "paid_in_capital": "300.00", "retained_earnings": "0", "force": False,
            "items": [{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}],
        })
        args = {"product_id": product_id, "quantity": 8, "adjust_date": "2026-06-15",
                "reason": "实盘短少两件", "idempotency_key": "proto-summary-adjust", "gain_account_code": "6601"}
        pending = card("adjust_inventory", args)
        if name == "AdjustInventory":
            assert "2026-06-15" in pending["summary"] and "60.00" in pending["summary"]
            return pending["summary"], (product_id,)
        token = pending["confirm_token"]
        assert approve(token)
        result = _call("adjust_inventory", {**args, "confirm_token": token})
        assert result.isError is False, result
        adj_id = _payload(result)["adjustment_id"]
        if name == "ApproveInventoryAdjustment":
            tool = "approve_inventory_adjustment"
            final_args = {
                "product_id": product_id, "adj_id": adj_id, "disposition": "management",
                "approve_date": "2026-06-30", "gain_account_code": "6601",
            }
            pending = card(tool, final_args)
            assert "2026-06-30" in pending["summary"] and "60.00" in pending["summary"]
        else:
            tool = "reverse_inventory_adjustment"
            final_args = {
                "product_id": product_id, "adj_id": adj_id, "reason": "合成原盘点差异复核",
            }
            pending = card(tool, final_args)
            assert "2026-06-15" in pending["summary"]
        if check_final_card is not None:
            check_final_card(tool, final_args, pending)
        return pending["summary"], (product_id, adj_id)

    # One real unpaid service sale. The order has an actual party, amount, and journal.
    product_id, _ = api_create_product(client, headers, track_inventory=False, category="服务")
    customer_id, _ = api_create_customer(client, headers, name="协议摘要客户")
    if name in ("CancelOrder", "ReturnOrder"):
        posted = post("/api/sales/no-invoice", {
            "customer_id": customer_id, "business_date": "2026-06-03",
            "items": [{"product_id": product_id, "quantity": 2, "gross_unit_price": "101.00"}],
            "payment_status": "unpaid", "idempotency_key": "proto-summary-sale",
        })
        order_id = posted["data"]["sale_id"]
        if name == "CancelOrder":
            pending = card("cancel_sale_order", {"order_id": order_id})
            assert "2026-06-03" in pending["summary"] and "202.00" in pending["summary"]
            return pending["summary"], (order_id,)
        pending = card("return_sale_order", {
            "order_id": order_id, "return_date": "2026-06-05", "reason": "实际退一件",
            "idempotency_key": "proto-summary-return", "items": [{"product_id": product_id, "quantity": 1}],
        })
        assert "2026-06-05" in pending["summary"] and "×1" in pending["summary"]
        return pending["summary"], (order_id, product_id)

    assert name == "ReverseInvoice"
    common = {"direction": "out", "invoice_type": "ordinary", "certification_status": "n_a",
              "counterparty_name": "协议摘要客户", "seller_name": "合成账本",
              "buyer_name": "协议摘要客户", "partner_id": customer_id}
    post("/api/invoices/quick", {
        **common, "invoice_no": "PROTO-SUMMARY-BLUE", "issue_date": "2026-06-03",
        "business_date": "2026-06-03", "is_red_invoice": False, "sale_order_action": "auto_create",
        "amount_with_tax": "101.00", "tax_amount": "1.00", "tax_rate": "0.01",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": "100.00",
                   "tax_rate": "0.01", "tax_amount": "1.00", "amount_with_tax": "101.00"}],
    })
    db.expire_all()
    blue = db.query(models.Invoice).filter_by(account_id=aid, invoice_no="PROTO-SUMMARY-BLUE").one()
    line = blue.items[0]
    post("/api/invoices/quick", {
        **common, "invoice_no": "PROTO-SUMMARY-RED", "issue_date": "2026-06-03",
        "is_red_invoice": True, "related_original_invoice_id": blue.id,
        "change_type": "return", "change_date": "2026-06-03",
        "amount_without_tax": "-100.00", "amount_with_tax": "-101.00", "tax_amount": "-1.00",
        "tax_rate": "0.01",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": "100.00",
                   "tax_rate": "0.01", "amount_without_tax": "-100.00", "tax_amount": "-1.00",
                   "amount_with_tax": "-101.00", "original_invoice_item_id": line.id}],
    })
    db.expire_all()
    red = db.query(models.Invoice).filter_by(account_id=aid, invoice_no="PROTO-SUMMARY-RED").one()
    final_args = {"invoice_id": blue.id, "red_invoice_id": red.id, "reason": "同日真实红票"}
    pending = card("reverse_invoice", final_args)
    assert "PROTO-SUMMARY-BLUE" in pending["summary"] and "PROTO-SUMMARY-RED" in pending["summary"]
    assert "2026-06-03" in pending["summary"] and "-101.00" in pending["summary"]
    if check_final_card is not None:
        check_final_card("reverse_invoice", final_args, pending)
    return pending["summary"], (blue.id, red.id)



@pytest.mark.parametrize("name", ["ApproveInventoryAdjustment", "ReverseInventoryAdjustment", "ReverseInvoice"])
@pytest.mark.parametrize("close_after_approval", [False, True], ids=["real_write", "closed_after_approval"])
def test_preconfirmation_does_not_hold_business_write_lock(
        name, close_after_approval, mcp, client, approve_card, monkeypatch):
    """A real pending card must coexist with an independent SQLite writer;
    only the approved, revalidated command may post or reverse business facts.
    """
    from datetime import date
    from sqlalchemy import event
    from database import get_engine
    from models_finance import Ledger, AccountMove
    from services.accounting_periods import mark_period_closed
    from services import inventory_adjustment_source as adjustment_source
    from operation_result import EntityType

    tools, db = mcp

    def verify(tool, args, pending):
        selected = tools.get_connection_context({})["current_account"]
        token = pending["confirm_token"]
        prior = _summary_business_rows(db)
        listing = tools.get_pending_confirmations({})["pending"]
        assert any(card["confirm_token"] == token and not card["approved"] for card in listing)

        # A host without a real token cannot obtain a write card or touch the original.
        with monkeypatch.context() as anonymous:
            anonymous.delenv("INVENTORY_MCP_ACCESS_TOKEN")
            refused = _call(tool, args)
            assert refused.isError and _payload(refused)["error"]["code"] == "AUTH_REQUIRED"
        assert _summary_business_rows(db) == prior

        # Even an authorized user selecting the wrong book must not read/use
        # these original IDs. Select the intended book again explicitly.
        db.rollback()
        _other_book(client, tools)
        wrong_book_before = _summary_business_rows(db)
        refused = _call(tool, args)
        assert refused.isError and "confirm_token" not in _payload(refused)
        assert _payload(refused)["error"]["code"] in {"INVOICE_NOT_FOUND", "VALIDATION_ERROR", "PRODUCT_NOT_FOUND"}
        assert _summary_business_rows(db) == wrong_book_before
        _select_book(tools, selected["id"])
        db.rollback()
        assert approve_card(token)
        before = _summary_business_rows(db)
        assert any(card["confirm_token"] == token and card["approved"]
                   for card in tools.get_pending_confirmations({})["pending"])

        ledger = db.query(Ledger).filter_by(account_uid=selected["ledger_uid"]).one()
        ledger_id = ledger.id
        if close_after_approval:
            # Synthetic independent month-close fact, not an authorization bypass;
            # the live approved request must freshly enforce it and preserve all business rows.
            mark_period_closed(db, ledger_id, "2026-06")
            db.commit()

        statements = []
        engine = get_engine()
        def observe(connection, cursor, statement, parameters, context, executemany):
            if statement.strip().upper() == "BEGIN IMMEDIATE":
                statements.append("locked")
        event.listen(engine, "before_cursor_execute", observe)
        try:
            result = _call(tool, {**args, "confirm_token": token})
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        if close_after_approval:
            assert result.isError and _payload(result)["error"]["code"] == "PERIOD_CLOSED", result
            assert _summary_business_rows(db) == before
            return
        assert result.isError is False and _payload(result)["ok"] is True, result
        assert statements, "正式执行必须仍用上一层实际 BEGIN IMMEDIATE 写锁"
        db.expire_all()
        if tool == "reverse_invoice":
            blue = db.get(models.Invoice, args["invoice_id"])
            red = db.get(models.Invoice, args["red_invoice_id"])
            assert blue.is_reversed and red.booked_date_l1 == date(2026, 6, 3)
            moves = db.query(AccountMove).filter_by(
                ledger_id=ledger_id, source_type=EntityType.INVOICE.value,
                source_id=red.id, state="posted").all()
            assert len(moves) == 1
            assert sum((line.debit_l2 for line in moves[0].line_ids), Decimal(0)) == Decimal("101.00")
            assert sum((line.credit_l2 for line in moves[0].line_ids), Decimal(0)) == Decimal("101.00")
        else:
            actual = db.query(models.Inventory).filter_by(
                account_id=selected["id"], product_id=args["product_id"]).one()
            original = db.query(models.StockMove).filter_by(
                account_id=selected["id"], product_id=args["product_id"],
                source_type=adjustment_source.SOURCE, source_id=args["adj_id"]).one()
            orig_move = db.query(AccountMove).filter_by(
                ledger_id=ledger_id, source_type=adjustment_source.SOURCE,
                source_id=args["adj_id"], is_reversal=False).one()
            assert original.quantity_l1 == -2 and original.total_cost_l2 == Decimal("60.00")
            if tool == "approve_inventory_adjustment":
                approval = db.query(AccountMove).filter_by(
                    ledger_id=ledger_id, source_type=adjustment_source.APPROVAL,
                    source_id=args["adj_id"], is_reversal=False, state="posted").one()
                assert approval.date_l1 == date(2026, 6, 30)
                assert actual.quantity_l4 == 8
            else:
                mirror = db.query(models.StockMove).filter_by(
                    account_id=selected["id"], source_type=adjustment_source.SOURCE + "_reversal",
                    source_id=args["adj_id"]).one()
                reversal = db.query(AccountMove).filter_by(
                    ledger_id=ledger_id, reversed_entry_id=orig_move.id, is_reversal=True).one()
                assert mirror.quantity_l1 == 2 and mirror.total_cost_l2 == Decimal("60.00")
                assert reversal.date_l1 == orig_move.date_l1 and actual.quantity_l4 == 10
        assert _summary_business_rows(db) != before

    _actual_summary_case(name, mcp, client, approve_card, check_final_card=verify)


class Test待确认摘要与清单:
    def test_摘要带出对象名称金额日期(self, mcp):
        tools, _ = mcp
        expense_id = _create_expense(tools)

        pending = _payload(_call("reverse_expense", {"expense_id": expense_id}))

        assert pending["summary"].startswith("红冲费用 #")
        assert "100.00 元" in pending["summary"] and "2026-06-03" in pending["summary"]
        assert pending["expires_in_seconds"] > 29 * 60
        assert "get_pending_confirmations" in pending["ai_instruction"]

    @pytest.mark.parametrize("name", sorted(IRREVERSIBLE_COMMANDS))
    def test_每条不可逆命令的摘要都取得到编号(self, name, request):
        """Static templates render fixture IDs; facts-dependent cards must read real source records."""
        import commands  # noqa: F401  导入即完成命令注册
        from commands.base import _registry
        from commands.confirmation import declaration_for

        cls = next(item for item in _registry if item.__name__ == name)
        cmd = _bare_command(cls)
        if name == "ReverseProjectCostTransfer":
            cmd.data = SimpleNamespace(transfer_id=7)

        dynamic = {"AdjustInventory", "ApproveInventoryAdjustment", "ReverseInventoryAdjustment",
                   "CancelOrder", "ReturnOrder", "ReverseInvoice"}
        if name in dynamic:
            summary, expected_ids = _actual_summary_case(
                name, request.getfixturevalue("mcp"), request.getfixturevalue("client"),
                request.getfixturevalue("approve_card"),
            )
            assert "?" not in summary, summary
            assert all(f"#{identity}" in summary for identity in expected_ids), summary
        else:
            summary = declaration_for(cmd).summary
            assert "?" not in summary, summary
            assert "7" in summary or name == "SwitchTaxpayerType", summary

    def test_有效期半小时且过期记录会被清掉(self, mcp, client):
        from sqlalchemy import text
        from commands import confirmation
        from os import environ

        tools, db = mcp
        assert confirmation.TOKEN_TTL == 30 * 60
        tools.add_product({"name": "过期确认样例", "sku": "PROTO-STALE", "category": "商品",
                           "unit": "个", "track_inventory": False})
        product = db.query(models.Product).filter_by(sku="PROTO-STALE").one()
        first = _payload(_call("delete_product", {"product_id": product.id}))
        token = first["confirm_token"]
        stale = confirmation.pending_command_store.get(token)
        assert stale is not None and not stale.approved
        stale.created_at = time.time() - confirmation.TOKEN_TTL - 1
        confirmation.pending_command_store.put(stale)  # isolated historical card age only

        book = tools.get_connection_context({})["current_account"]
        headers = {**make_headers(account_id=book["id"]),
                   "Authorization": "Bearer " + environ["INVENTORY_MCP_ACCESS_TOKEN"],
                   "X-Ledger-UID": book["ledger_uid"]}

        def physical_count():
            db.expire_all()
            return db.execute(text(
                "SELECT COUNT(*) FROM pending_command_confirms WHERE token = :t"),
                {"t": token}).scalar()

        assert physical_count() == 1
        listing = _payload(_call("get_pending_confirmations", {}))["pending"]
        assert all(row["confirm_token"] != token for row in listing)
        assert client.get(f"/api/confirm/{token}/status", headers=headers).json()["status"] == "not_found"
        assert client.post(f"/api/confirm/{token}", headers=headers).status_code == 404
        assert physical_count() == 1  # read API does not mutate expired records
        assert db.get(models.Product, product.id) is not None
        # Physical cleanup is an explicit maintenance operation, not a GET side effect.
        db.rollback()
        confirmation.pending_command_store.purge_expired()
        assert physical_count() == 0

    def test_AI能查到用户是否已在界面确认(self, mcp, approve_card):
        tools, _ = mcp
        expense_id = _create_expense(tools)
        token = _payload(_call("reverse_expense", {"expense_id": expense_id}))["confirm_token"]

        def listed():
            return next(row for row in _payload(_call("get_pending_confirmations", {}))["pending"]
                        if row["confirm_token"] == token)

        assert listed()["approved"] is False
        assert listed()["seconds_left"] > 29 * 60

        assert approve_card(token) is True
        assert listed()["approved"] is True

    def test_别的账本的待确认不外泄(self, mcp, client):

        tools, db = mcp
        expense_id = _create_expense(tools)
        _call("reverse_expense", {"expense_id": expense_id})
        _other_book(client, tools)

        assert _payload(_call("get_pending_confirmations", {}))["pending"] == []


READ_TOOLS = {
    "list_expenses": "expenses", "list_receipts": "receipts", "list_payments": "payments",
    "list_fixed_assets": "fixed_assets", "list_purchase_orders": "purchase_orders",
    "list_projects": "projects", "list_bank_transactions": "bank_transactions",
    "list_invoice_intakes": "intakes",
}


class Test读工具:
    def test_新读工具都成对登记且参数带说明(self):
        from mcp_server import tools

        templates = {item["name"]: item for item in tools.TOOL_TEMPLATES}
        for name in (*READ_TOOLS, "get_enums", "get_pending_confirmations"):
            assert name in templates and name in tools.TOOL_HANDLERS, name
            for param, schema in templates[name]["inputSchema"]["properties"].items():
                assert schema.get("description"), (name, param)

    @pytest.mark.parametrize("name,key", sorted(READ_TOOLS.items()))
    def test_空账本也能调用且返回清单键(self, mcp, name, key):
        payload = _payload(_call(name, {}))

        assert payload["ok"] is True and payload[key] == []

    def test_改之前查得到费用编号(self, mcp):
        tools, _ = mcp
        expense_id = _create_expense(tools)

        june = _payload(_call("list_expenses", {"date_from": "2026-06-01", "date_to": "2026-06-30",
                                                "is_reversed": False}))["expenses"]
        row = next(item for item in june if item["id"] == expense_id)

        assert row["amount"] == 100.0 and row["expense_date"] == "2026-06-03"
        assert row["category"] == enums.EXPENSE_CATEGORIES[0]
        assert _payload(_call("list_expenses", {"date_from": "2026-07-01"}))["expenses"] == []

    def test_收件箱里没入账的草稿列得出来(self, mcp, tmp_path):
        from tests.fixtures.invoice_text_pdf import make_pdf

        tools, _ = mcp
        sample = tmp_path / "读工具样例.pdf"
        sample.write_bytes(make_pdf())
        intake_id = tools.upload_invoice_intake({"file_path": str(sample)})["id"]

        rows = _payload(_call("list_invoice_intakes", {"status": "pending"}))["intakes"]

        assert [row["id"] for row in rows] == [intake_id]
        assert rows[0]["invoice_no"] is None and rows[0]["original_filename"] == "读工具样例.pdf"

    def test_合法值清单与网页下拉同源(self, mcp):
        import enums as enum_module

        payload = _payload(_call("get_enums", {}))

        assert payload["values"]["expense_categories"] == list(enum_module.EXPENSE_CATEGORIES)
        assert payload["values"]["expense_functional_categories"] == list(
            enum_module.EXPENSE_FUNCTIONAL_CATEGORIES)
        assert payload["labels"] == json.loads(json.dumps(enum_module.ENUM_LABELS, ensure_ascii=False))

    def test_条数越界给结构化错误(self, mcp):
        result = _call("list_expenses", {"limit": 0})

        assert result.isError is True
        error = _payload(result)["error"]
        assert set(error) == ERROR_KEYS and error["code"] == "VALIDATION_ERROR"


# 写了但没有读的那几类对象：垫付单、现金流水、个人流水、存货余额、往来余额
MORE_READ_TOOLS = {
    "list_personal_advances": "personal_advances",
    "list_cash_transactions": "cash_transactions",
    "list_personal_transactions": "personal_transactions",
    "list_inventory_balances": "inventory",
}


class Test读工具补遗:
    def test_都成对登记且参数带说明(self, mcp):
        from mcp_server import tools

        templates = {item["name"]: item for item in tools.TOOL_TEMPLATES}
        for name in (*MORE_READ_TOOLS, "list_partner_balances"):
            assert name in templates and name in tools.TOOL_HANDLERS, name
            for param, schema in templates[name]["inputSchema"]["properties"].items():
                assert schema.get("description"), (name, param)

    @pytest.mark.parametrize("name,key", sorted(
        item for item in MORE_READ_TOOLS.items() if item[0] != "list_personal_transactions"))
    def test_空账本也能调用且返回清单键(self, mcp, name, key):
        payload = _payload(_call(name, {}))

        assert payload["ok"] is True and payload[key] == []

    def test_空账本的个人流水返回空清单与零合计(self, mcp):
        payload = _payload(_call("list_personal_transactions", {}))

        assert payload["ok"] is True
        assert payload["personal_transactions"]["items"] == []
        assert payload["personal_transactions"]["sum_balance"] == 0.0

    def test_垫付单查得到未还余额(self, mcp):
        """偿还前要能查到真实编号与未还金额；未还 = 金额 − 已还（与网页同一份派生）。

        同时验筛选项真的在筛：按垫付人过滤时不能把别人的单也带出来。
        """
        tools, _ = mcp
        created = tools.create_personal_advance({
            "advancer_name": "虚构垫付人", "amount": 500,
            "advance_date": "2026-06-05",
            "debit_account_code": "6601",
            "description": "虚构：垫付办公用品",
        })
        assert created["ok"] is True, created
        advance_id = created["result"]["data"]["id"]
        tools.create_personal_advance({
            "advancer_name": "别的垫付人", "amount": 300,
            "advance_date": "2026-06-06", "debit_account_code": "6601",
            "description": "虚构：另一张垫付单",
        })

        rows = _payload(_call("list_personal_advances", {"advancer_name": "虚构"}))["personal_advances"]

        assert [row["id"] for row in rows] == [advance_id], rows
        row = rows[0]
        assert float(row["amount"]) == 500.0
        assert float(row["remaining_amount"]) == 500.0, row
        assert row["repayment_status"] == "unpaid" and row["is_reversed"] is False
        assert row["advance_date"].startswith("2026-06-05")

    def test_现金流水查得到编号与是否已红冲(self, mcp):
        _, db = mcp
        # 离线假夹具代表已存在的历史数据；不通过现金新建、编辑或红冲接口制造。
        old = models.CashFlowTransaction(
            account_id=get_account_id(), type="outflow", amount_l1=Decimal("30.00"),
            transaction_date_l1=datetime(2026, 6, 10), flow_category_l2="operating",
            description="虚构：只读历史流水", is_reversed=False,
        )
        db.add(old)
        db.commit()
        transaction_id = old.id
        before = db.query(models.CashFlowTransaction).count()

        response = _call("list_cash_transactions",
                         {"date_from": "2026-06-01", "date_to": "2026-06-30"})
        assert response.isError is False
        rows = _payload(response)["cash_transactions"]
        row = next(item for item in rows if item["transaction_id"] == transaction_id)
        assert row["amount"] == 30.0 and row["type"] == "outflow"
        assert row["is_reversed"] is False and row["flow_category"] == "operating"

        db.expire_all()
        assert db.query(models.CashFlowTransaction).count() == before
        saved = db.get(models.CashFlowTransaction, transaction_id)
        assert saved.amount_l1 == Decimal("30.00") and saved.is_reversed is False

    def test_个人流水查得到编号与合计(self, mcp):
        tools, _ = mcp
        created = tools.create_personal_txn({
            "type": "expense", "amount": "88.00", "date": "2026-06-12",
            "category": enums.PERSONAL_EXPENSE_CATEGORIES[1],
            "description": "虚构：个人支出",
        })
        assert created["ok"] is True, created

        payload = _payload(_call("list_personal_transactions", {"type": "expense"}))

        assert payload["personal_transactions"]["sum_expense"] == 88.0
        assert payload["personal_transactions"]["items"][0]["amount"] == 88.0

    def test_存货余额按流入累计给数量(self, mcp):
        """数量取库存流水累计，不拿最低库存或进价顶替：建了商品还没入库，数量就是 0。"""
        tools, db = mcp
        tools.add_product({"name": "虚构存货样例", "sku": "READ-INV-01", "category": "商品",
                           "unit": "个", "track_inventory": True})
        db.expire_all()
        product = db.query(models.Product).filter(models.Product.sku == "READ-INV-01").first()
        product.min_stock_l3 = 5
        db.commit()

        rows = _payload(_call("list_inventory_balances", {"search": "虚构存货"}))["inventory"]

        assert len(rows) == 1, rows
        assert rows[0]["product_sku"] == "READ-INV-01"
        assert rows[0]["quantity"] == 0, "没入库不能有数量"
        assert rows[0]["min_stock"] == 5 and rows[0]["is_alert"] is True

    def test_往来余额必须给期间(self, mcp):
        """余额是某段期间的期初/期末：不给期间就明确拒绝，不用今天替用户假定。"""
        missing = _call("list_partner_balances", {"party_type": "customer"})

        assert missing.isError is True
        assert _payload(missing)["error"]["code"] == "TRUTH_SOURCE_FIELD_MISSING"

    def test_往来余额主体类型不合法给结构化错误(self, mcp):
        bad = _call("list_partner_balances", {"party_type": "employee",
                                              "start_date": "2026-01-01",
                                              "end_date": "2026-06-30"})

        assert bad.isError is True
        assert _payload(bad)["error"]["code"] == "VALIDATION_ERROR"

    def test_往来余额空账本返回零汇总(self, mcp):
        payload = _payload(_call("list_partner_balances", {
            "party_type": "customer", "start_date": "2026-01-01", "end_date": "2026-06-30"}))

        assert payload["partner_balances"]["summary"]["partner_count"] == 0
        assert payload["partner_balances"]["items"] == []


class Test收件草稿清理:
    """残稿要清得掉，已入账的要挡住：删除工具是入账失败之外的唯一出路。"""

    def _draft(self, db, status="pending", invoice_no=None):
        from decimal import Decimal

        row = models.InvoiceIntake(
            account_id=get_account_id(), source="upload", status=status,
            original_filename="残稿.jpg", invoice_no=invoice_no,
            amount_with_tax=Decimal("120.00"))
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id

    def _approved_call(self, name, arguments, approve_card):
        """不可逆工具：先拿令牌、由用户批准，再带令牌重试。"""
        token = _payload(_call(name, arguments))["confirm_token"]
        assert approve_card(token) is True
        return _call(name, {**arguments, "confirm_token": token})

    def test_update_cannot_create_second_normalized_number(self, mcp):
        tools, db = mcp
        first = self._draft(db, invoice_no="Ａb 001")
        second = self._draft(db)
        result = _call("update_invoice_intake", {"intake_id": second, "invoice_no": "AB001"})
        assert result.isError and _payload(result)["error"]["code"] == "INVOICE_DUPLICATE_NUMBER"
        assert tools.get_invoice_intake({"intake_id": second})["invoice_no"] is None
        assert tools.get_recording_status({"invoice_no": "ab001"})["intake_id"] == first

    def test_lookup_drafts_by_normalized_number_never_guesses(self, mcp):
        _, db = mcp
        first = self._draft(db, invoice_no="Ａb 001")
        pending = _payload(_call("get_recording_status", {"invoice_no": "ab001"}))
        assert pending["intake_id"] == first and pending["status"] == "draft"
        assert "direction" in pending["missing_face_fields"] and pending["missing_fields"]
        second = self._draft(db, invoice_no="AB001")
        multiple = _payload(_call("get_recording_status", {"invoice_no": "AB001"}))
        assert multiple["status"] == "ambiguous" and set(multiple["intake_ids"]) == {first, second}
        assert _payload(_call("get_recording_status", {"intake_id": first}))["status"] == "draft"
        assert db.query(models.IntakeBusiness).count() == 0

    def test_待补全草稿删得掉且不动总账(self, mcp, approve_card):
        from models_finance import AccountMove

        tools, db = mcp
        intake_id = self._draft(db, invoice_no="CLEAN-0001")
        moves_before = db.query(AccountMove).count()

        done = self._approved_call("delete_invoice_intake", {"intake_id": intake_id}, approve_card)
        assert done.isError is False, done
        assert _payload(done)["ok"] is True

        db.expire_all()
        assert db.query(models.InvoiceIntake).filter(
            models.InvoiceIntake.id == intake_id).first() is None
        assert db.query(AccountMove).count() == moves_before, "删草稿不该产生或删除凭证"

    def test_已入账草稿删不掉(self, mcp, approve_card):
        """已入账是业务事实，撤销只能冲红发票，不能靠删草稿。"""
        tools, db = mcp
        intake_id = self._draft(db, status="posted", invoice_no="CLEAN-0002")

        refused = self._approved_call("delete_invoice_intake", {"intake_id": intake_id}, approve_card)

        assert refused.isError is True, refused
        assert _payload(refused)["error"]["code"] == ErrorCode.INTAKE_BUSINESS_LOCKED.value
        db.expire_all()
        assert db.query(models.InvoiceIntake).filter(
            models.InvoiceIntake.id == intake_id).first() is not None

    def test_编号不存在给结构化错误(self, mcp):
        """A missing source must be refused before a card can ask the user to approve it."""
        tools, db = mcp
        before = tools.get_pending_confirmations({})["pending"]
        source_rows = _summary_business_rows(db)
        refused = _call("delete_invoice_intake", {"intake_id": 987654321})
        assert refused.isError is True, refused
        assert _payload(refused)["error"]["code"] == ErrorCode.INTAKE_NOT_FOUND.value
        assert "confirm_token" not in _payload(refused)
        assert tools.get_pending_confirmations({})["pending"] == before
        assert _summary_business_rows(db) == source_rows


@pytest.mark.parametrize("value", [None, 0, "false", [], {}])
def test_invalid_preview_flag_never_posts(mcp, value):
    tools, _ = mcp
    result = _call("create_expense", _expense_args(dry_run=value))
    assert tools.list_expenses({})["total"] == 0
    assert result.isError is True
    error = _payload(result)["error"]
    assert set(error) == ERROR_KEYS and error["code"] == "VALIDATION_ERROR"
    assert "dry_run" in error["message"]


def test_paged_lists_accept_and_report_offsets(mcp):
    tools, _ = mcp
    schemas = {t["name"]: t["inputSchema"]["properties"] for t in tools.TOOL_TEMPLATES}
    names = {*READ_TOOLS, *MORE_READ_TOOLS, "list_sale_orders", "list_invoices", "list_journal_entries"}
    for name in sorted(names):
        payload = _payload(_call(name, {"offset": 2, "limit": 1}))
        page = payload["personal_transactions"] if name == "list_personal_transactions" else payload
        assert page["offset"] == 2 and page["total"] == page["returned"] == 0, name
        assert page["next_offset"] is None and page["has_more"] is False, name
        assert schemas[name]["offset"]["minimum"] == 0, name


def test_same_day_page_does_not_repeat_first_record(mcp):
    tools, _ = mcp
    ids = [tools.create_expense(_expense_args(amount=amount))["result"]["entity_id"]
           for amount in (11, 22, 33)]
    for name, key in [("list_expenses", "expenses"), ("list_journal_entries", "entries")]:
        query = {"date_from": "2026-06-03", "date_to": "2026-06-03", "limit": 2}
        first = _payload(_call(name, query))
        last = _payload(_call(name, dict(query, offset=2)))
        assert len(last[key]) == 1 and last[key][0] not in first[key]
        assert first["total"] == last["total"] == 3
        assert first["has_more"] and first["next_offset"] == 2
        assert not last["has_more"] and last["next_offset"] is None
        if name == "list_expenses":
            assert [row["id"] for row in first[key] + last[key]] == ids[::-1]


def test_bad_page_and_date_inputs_are_not_empty_results(mcp):
    for name, args in [
        ("list_invoices", {"limit": -1}), ("list_journal_entries", {"limit": True}),
        ("list_expenses", {"offset": -1}), ("list_inventory_balances", {"offset": False}),
        ("list_invoices", {"direction": "invalid"}),
        ("list_expenses", {"date_from": "2026-03-02", "date_to": "2026-03-01"}),
    ]:
        result = _call(name, args)
        assert result.isError, (name, args)
        assert _payload(result)["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("key", ["dryRun", "dry-run", "dryrun", "dry_rum", "preview"])
def test_misspelled_preview_never_posts(mcp, key):
    tools, _ = mcp
    result = _call("create_expense", _expense_args(**{key: True}))
    assert tools.list_expenses({})["total"] == 0
    assert result.isError and "dry_run" in _payload(result)["error"]["message"]


def test_retry_reports_recorded_expense_amount(mcp):
    """同请求号、同事实重试返回首次结果；同请求号改了事实必须被拒。

    幂等键只认「同一笔的重提」，不是「换金额重记」的通行证：
    金额、日期、类别、付款方式任一项与原单不符时按 DUPLICATE_ENTRY 拒绝，
    与 test_expense_idempotency 同口径。
    """
    args = _expense_args(request_id="expense-retry-001")
    original = _payload(_call("create_expense", args))
    same = _payload(_call("create_expense", args))
    assert same["result"]["entity_id"] == original["result"]["entity_id"]
    assert same["result"]["changes"]["replayed"]
    assert same["amount"] == same["result"]["data"]["amount"] == 100
    assert any("未重复" in warning for warning in same["warnings"])

    changed = _payload(_call("create_expense", dict(args, amount=999)))
    assert changed["ok"] is False
    assert changed["error"]["code"] == "DUPLICATE_ENTRY"
    assert "与本次提交不同" in changed["error"]["message"]
    assert _payload(_call("list_expenses", {}))["total"] == 1


@pytest.mark.parametrize("tool", ["get_sale_order", "get_purchase_order"])
def test_missing_order_never_returns_success(mcp, tool):
    result = _call(tool, {"order_id": 999999})
    assert result.isError
    assert _payload(result)["error"]["code"] == "ORDER_NOT_FOUND"


def test_unexpected_exception_is_parseable_and_private(mcp, monkeypatch):
    tools, _ = mcp

    def fail(_args):
        raise RuntimeError('内部信息 "private"\n不可回显')

    monkeypatch.setitem(tools.TOOL_HANDLERS, "list_expenses", fail)
    result = _call("list_expenses", {})
    assert result.isError
    error = _payload(result)["error"]
    assert set(error) == ERROR_KEYS and error["code"] == "INTERNAL_ERROR"
    assert "private" not in result.content[0].text


def test_undo_refuses_ambiguous_creation_time(mcp):
    tools, db = mcp
    _create_expense(tools)
    tools.create_expense(_expense_args(amount=33))
    rows = db.query(models.Expense).all()
    db.load_history((rows[1], {"created_at": rows[0].created_at}))
    result = _call("undo_last_operation", {"dry_run": True})
    assert result.isError
    assert "list_recent_operations" in _payload(result)["error"]["message"]


def test_echo_preview_lists_missing_fields_and_discloses_scope(mcp):
    result = _call("execute_intake_business", {"dry_run": True})
    assert result.isError
    error = _payload(result)["error"]
    assert set(error["data"]["missing_fields"]) == {"intake_id", "preview_token"}
    args = {"dry_run": True, "name": "预演商品", "sku": "TEST-PREVIEW",
            "unit": "个", "category": "商品", "track_inventory": False}
    preview = _payload(_call("add_product", args))
    assert preview["dry_run"] and preview["preview_scope"] == "master_data"
    assert "全批预演回滚" in preview["message"] and "未建档" in preview["message"]
    assert not _payload(_call("list_products", {}))["products"]


def test_missing_ledger_is_not_zero_journals(mcp, client):
    from models_finance import Ledger, LedgerAccount, LedgerAccountBalance, AccountMove

    tools, db = mcp
    book = _other_book(client, tools)
    ledger = db.query(Ledger).filter_by(account_uid=book["ledger_uid"]).one()
    chart = db.query(LedgerAccount).filter_by(ledger_id=ledger.id).all()
    balances = db.query(LedgerAccountBalance).filter(
        LedgerAccountBalance.ledger_account_id.in_([row.id for row in chart])).all()
    assert chart and balances
    assert db.query(AccountMove).filter_by(ledger_id=ledger.id).count() == 0
    normal = _call("list_journal_entries", {})
    assert not normal.isError and _payload(normal)["total"] == 0

    # New accounts have a real chart. Missing GL is a historical read-only case,
    # represented only by an independent copied fixture; never alter the real source.
    source_bind = db.bind
    source_rows = _summary_business_rows(db)
    chart_ids = tuple(row.id for row in chart)
    ledger_id = ledger.id
    db.load_history(*[(row, None) for row in [*balances, *chart, ledger]])
    assert db.query(Ledger).filter_by(account_uid=book["ledger_uid"]).count() == 0
    result = _call("list_journal_entries", {})
    assert result.isError
    assert _payload(result)["error"]["code"] == "LEDGER_NOT_INITIALIZED"
    assert _summary_business_rows(db) == source_rows
    with source_bind.connect() as connection:
        assert connection.execute(Ledger.__table__.select().where(Ledger.id == ledger_id)).one()
        assert len(connection.execute(LedgerAccount.__table__.select().where(
            LedgerAccount.id.in_(chart_ids))).all()) == len(chart_ids)


def test_preview_targets_exact_expense_even_if_another_one_arrives(mcp, approve_card):
    tools, _ = mcp
    first = _create_expense(tools)
    preview = _payload(_call("undo_last_operation", {"dry_run": True}))
    second = tools.create_expense(_expense_args(amount=99))["result"]["entity_id"]
    assert "重调本" not in preview["message"]
    action = preview["next_action"]
    assert action == {"tool": "reverse_expense", "arguments": {"expense_id": first}}
    pending = _payload(_call(action["tool"], action["arguments"]))
    assert pending["status"] == "pending_confirmation"
    assert approve_card(pending["confirm_token"])
    done = _call(action["tool"], dict(action["arguments"], confirm_token=pending["confirm_token"]))
    assert not done.isError
    assert {e["id"]: e["is_reversed"] for e in tools.list_expenses({})["expenses"]} == {
        first: True, second: False}


def test_every_write_tool_rejects_unknown_top_level_fields(mcp):
    tools, _ = mcp
    for name in sorted(tools._WRITE_OPERATIONS):
        result = _call(name, {"dry_rum": True})
        assert result.isError, name
        assert _payload(result)["error"]["data"]["unknown_fields"] == ["dry_rum"], name
    result = _call("add_bank_account", {"bank_name": "测试银行", "dry_run": True})
    assert result.isError
    assert _payload(result)["error"]["data"]["missing_fields"] == ["account_number"]


def test_expense_preview_runs_duplicate_check_without_writing(mcp):
    """预演要跑重复检查，但一行都不许写。

    三条路径各测一次：①全新事实预演不写库；②换了请求号但事实相同的预演
    要报重复可疑；③同请求号同事实的预演识别为「已记录」并回显原单号。
    同请求号改了事实的预演按 DUPLICATE_ENTRY 拒（事实不符不是重放）。
    """
    tools, _ = mcp
    args = _expense_args(request_id="preview-repeat")
    pre = _payload(_call("create_expense", dict(args, dry_run=True)))
    assert pre["dry_run"] and tools.list_expenses({})["total"] == 0
    assert tools.list_journal_entries({})["total"] == 0
    posted = _payload(_call("create_expense", args))
    result = _call("create_expense", dict(args, request_id="preview-other", dry_run=True))
    assert result.isError and _payload(result)["error"]["code"] == "EXPENSE_DUPLICATE_SUSPECTED"
    replay = _payload(_call("create_expense", dict(args, dry_run=True)))
    assert replay["status"] == "already_recorded" and replay["expense_id"] == posted["result"]["entity_id"]
    assert replay["amount_with_tax"] == 100
    changed = _call("create_expense", dict(args, dry_run=True, amount=777))
    assert changed.isError and _payload(changed)["error"]["code"] == "DUPLICATE_ENTRY"
    assert tools.list_expenses({})["total"] == tools.list_journal_entries({})["total"] == 1


@pytest.mark.parametrize("args", [{}, {"request_id": " "}, {"intake_id": True},
                                  {"invoice_no": 123}, {"request_id": "a", "invoice_no": "b"},
                                  {"request_id": "a", "account_id": 2}])
def test_recording_status_needs_one_exact_key(mcp, args):
    result = _call("get_recording_status", args)
    assert result.isError
    assert _payload(result)["error"]["code"] in ("VALIDATION_ERROR", "INTAKE_INVALID_REFERENCE")


def test_recording_status_tracks_reversal_and_isolates_accounts(mcp, client, approve_card):

    tools, db = mcp
    key = {"request_id": "reconnect"}
    assert _payload(_call("get_recording_status", key))["status"] == "not_found"
    expense_id = tools.create_expense(_expense_args(**key))["result"]["entity_id"]
    status = _payload(_call("get_recording_status", key))
    assert status["status"] == "recorded" and status["amount"] == 100 and status["expense_id"] == expense_id
    initial = _payload(_call("reverse_expense", {"expense_id": expense_id}))
    assert _payload(_call("get_recording_status", key))["status"] == "recorded"
    assert approve_card(initial["confirm_token"])
    assert not _call("reverse_expense", {"expense_id": expense_id, "confirm_token": initial["confirm_token"]}).isError
    assert _payload(_call("get_recording_status", key))["status"] == "reversed"
    draft = Test收件草稿清理()._draft(db, invoice_no="ABC-OTHER")
    _other_book(client, tools)
    for args in (key, {"intake_id": draft}, {"invoice_no": "ABC-OTHER"}):
        assert _payload(_call("get_recording_status", args))["status"] == "not_found"


def test_invoice_preview_collects_missing_line_fields_and_accepts_supplier_id(mcp):
    result = _call("create_purchase_order_with_invoice", {
        "supplier_id": 420, "items": [{"product_id": 1}, {"tax_rate": 0}],
        "dry_run": True, "purchase_date": "2026-09-02", "payment_method": "company",
    })
    assert result.isError
    missing = _payload(result)["error"]["data"]["missing_fields"]
    assert set(missing) == {"issue_date", "invoice_no", "invoice_type", "amount_with_tax", "tax_amount",
                            "items[0].quantity", "items[0].unit_price", "items[0].tax_rate",
                            "items[1].product_id", "items[1].quantity", "items[1].unit_price"}

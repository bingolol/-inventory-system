"""MCP 协议层回归：经 SDK 的请求处理器调用工具，与真实会话走同一入口。

直调 tools.<处理函数> 会绕过 SDK 在工具之前执行的环节。不可逆工具的确认令牌
不在工具契约里，这条路径只有从协议入口调用才测得到。
"""
import asyncio
import dataclasses
import json
import re
import time
from types import SimpleNamespace

import pytest
from mcp import types

import enums
import models
from commands.confirmation import IRREVERSIBLE_COMMANDS, pending_command_store
from errors import BusinessError, ErrorCode
from helpers import get_account_id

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
def mcp(client, fresh_tables, db):
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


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

    def test_已批准的不可逆工具带令牌重试能真正执行(self, mcp):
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

        assert pending_command_store.approve(token) is True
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
    def test_每条不可逆命令的摘要都取得到编号(self, name):
        """模板里的字段必须真的在命令上，否则界面只会显示「红冲发票 #?」。"""
        import commands  # noqa: F401  导入即完成命令注册
        from commands.base import _registry
        from commands.confirmation import declaration_for

        cls = next(item for item in _registry if item.__name__ == name)
        cmd = _bare_command(cls)
        if name == "ReverseProjectCostTransfer":
            cmd.data = SimpleNamespace(transfer_id=7)

        summary = declaration_for(cmd).summary

        assert "?" not in summary, summary
        assert "7" in summary or name == "SwitchTaxpayerType", summary

    def test_有效期半小时且过期记录会被清掉(self, client, fresh_tables, db):
        from sqlalchemy import text

        from commands import confirmation

        assert confirmation.TOKEN_TTL == 30 * 60
        stale = confirmation.PendingCommand(
            token="f" * 32, command_name="ReverseExpense", summary="过期项",
            account_id=get_account_id(), operator="ai")
        stale.created_at = time.time() - confirmation.TOKEN_TTL - 1
        confirmation.pending_command_store.put(stale)

        listing = confirmation.pending_command_store.list_pending()

        assert all(row["token"] != stale.token for row in listing)
        db.expire_all()
        assert db.execute(text(
            "SELECT COUNT(*) FROM pending_command_confirms WHERE token = :t"),
            {"t": stale.token}).scalar() == 0

    def test_AI能查到用户是否已在界面确认(self, mcp):
        tools, _ = mcp
        expense_id = _create_expense(tools)
        token = _payload(_call("reverse_expense", {"expense_id": expense_id}))["confirm_token"]

        def listed():
            return next(row for row in _payload(_call("get_pending_confirmations", {}))["pending"]
                        if row["confirm_token"] == token)

        assert listed()["approved"] is False
        assert listed()["seconds_left"] > 29 * 60

        assert pending_command_store.approve(token) is True
        assert listed()["approved"] is True

    def test_别的账本的待确认不外泄(self, mcp):
        from tests.factories import ensure_default_account

        tools, db = mcp
        expense_id = _create_expense(tools)
        _call("reverse_expense", {"expense_id": expense_id})
        ensure_default_account(db, account_id=2, name="另一个账本", code="proto-other")
        db.commit()

        tools.set_current_account({"account_id": 2, "instance_id":
                                   tools.get_connection_context({})["identity"]["instance_id"]})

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

"""MCP 协议层回归：经 SDK 的请求处理器调用工具，与真实会话走同一入口。

直调 tools.<处理函数> 会绕过 SDK 在工具之前执行的环节。不可逆工具的确认令牌
不在工具契约里，这条路径只有从协议入口调用才测得到。
"""
import asyncio
import json

import pytest
from mcp import types

import enums
import models
from commands.confirmation import pending_command_store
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

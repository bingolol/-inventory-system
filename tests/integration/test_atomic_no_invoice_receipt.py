"""回归：确认、销售、收款和银行入账只有一个成功边界。"""
import asyncio
import json
from copy import deepcopy
from decimal import Decimal

import pytest

import models
from commands import confirmation
from factories import api_create_customer, api_create_product
from helpers import get_account_id, make_headers, uniq
from mcp_server import account_context, server, tools
from models_finance import AccountMove


_ROUTE = "/api/sales/no-invoice/with-company-receipt"
_TOOL = "create_no_invoice_sale_with_receipt"
_LEDGER_MODELS = (models.SaleOrder, models.Receipt, models.BankTransaction, AccountMove)


@pytest.fixture
def setup(client, monkeypatch):
    headers = make_headers(account_id=get_account_id())
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(), "instance_id": identity["instance_id"]})
    product_id, _ = api_create_product(client, headers, track_inventory=False, category="服务")
    customer_id, _ = api_create_customer(client, headers)
    bank = tools.add_bank_account(
        {"bank_name": "虚构到账行", "account_number": "00000000000001"})["bank_account"]["id"]
    bank2 = tools.add_bank_account(
        {"bank_name": "虚构另一个银行", "account_number": "00000000000002"})["bank_account"]["id"]
    payload = {
        "sale": {
            "customer_id": customer_id, "business_date": "2026-06-05",
            "items": [{"product_id": product_id, "quantity": 1, "gross_unit_price": "226.00"}],
            "idempotency_key": uniq("atomic-sale"),
        },
        "receipt_date": "2026-06-05", "bank_account_id": bank, "amount": "226.00",
    }
    token = confirmation._auto_confirm.set(False)
    try:
        yield payload, headers, bank2
    finally:
        confirmation._auto_confirm.reset(token)


def _sizes(db):
    db.expire_all()
    return tuple(db.query(model).count() for model in _LEDGER_MODELS)


def _mcp(payload):
    result = asyncio.run(server.call_tool(_TOOL, deepcopy(payload)))
    texts = result if isinstance(result, list) else result.content
    return json.loads(texts[0].text)


def _approve(client, headers, token):
    result = client.post(f"/api/confirm/{token}", headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "approved"


def test_mcp_preview_native_http_approval_and_retry(client, db, setup):
    payload, headers, other_bank = setup
    before = _sizes(db)
    draft = _mcp({**payload, "dry_run": True})
    assert draft["dry_run"] and draft["amount"] == "226.00", draft
    assert "不要另问口头确认" in draft["message"]
    assert "重新预演" in draft["message"]
    company = db.get(models.Account, get_account_id())
    customer = db.get(models.Customer, payload["sale"]["customer_id"])
    bank = db.get(models.BankAccount, payload["bank_account_id"])
    assert draft["account_name"] == company.name
    assert draft["customer_name"] == customer.name
    assert draft["bank_account_name"] == bank.bank_name
    assert bank.account_number not in json.dumps(draft, ensure_ascii=False)
    assert "sale_id" not in draft and _sizes(db) == before

    bad = _mcp({**payload, "amount": "225.00"})
    assert bad["error"]["code"] == "VALIDATION_ERROR", bad
    assert "confirm_token" not in bad and _sizes(db) == before

    pending = _mcp(payload)
    assert pending["status"] == "pending_confirmation", pending
    assert "226.00" in pending["summary"]
    assert f"#{payload['bank_account_id']}" in pending["summary"]
    assert _sizes(db) == before
    token = pending["confirm_token"]
    assert _mcp({**payload, "confirm_token": token})["confirm_token"] == token
    visible = client.get("/api/confirm/pending", headers=headers)
    assert visible.status_code == 200, visible.text
    card = next(item for item in visible.json()["pending"] if item["confirm_token"] == token)
    assert card["summary"] == pending["summary"]
    for label in (company.name, customer.name, bank.bank_name, "2026-06-05", "226.00"):
        assert label in card["summary"], card
    assert bank.account_number not in card["summary"]

    # 仅改为另一本账的请求上下文就不可见/不可批；旧会计路径不变。
    wrong_book = make_headers(account_id=int(get_account_id()) + 1000)
    other = client.get("/api/confirm/pending", headers=wrong_book)
    assert other.status_code == 200 and token not in other.text, other.text
    invisible = client.get(f"/api/confirm/{token}/status", headers=wrong_book)
    assert invisible.status_code == 200 and invisible.json()["status"] == "not_found"
    denied = client.post(f"/api/confirm/{token}", headers=wrong_book)
    assert denied.status_code == 404 and bank.bank_name not in denied.text
    denied_delete = client.delete(f"/api/confirm/{token}", headers=wrong_book)
    assert denied_delete.status_code == 404
    assert _sizes(db) == before

    _approve(client, headers, token)
    assert _sizes(db) == before
    changed = _mcp({**payload, "bank_account_id": other_bank, "confirm_token": token})
    assert changed["status"] == "pending_confirmation" and changed["confirm_token"] != token
    assert _sizes(db) == before

    posted = _mcp({**payload, "confirm_token": token})["result"]
    order = db.get(models.SaleOrder, posted["sale_id"])
    receipt = db.get(models.Receipt, posted["receipt_id"])
    inflow = db.get(models.BankTransaction, posted["bank_transaction_id"])
    assert order.payment_status == "paid" and order.total_price_l1 == Decimal("226.00")
    assert receipt.settled_entity_id == order.id and receipt.bank_transaction_id == inflow.id
    assert inflow.bank_account_id == payload["bank_account_id"]
    after = _sizes(db)
    assert after[:3] == tuple(n + 1 for n in before[:3]) and after[3] > before[3]
    replay = _mcp(payload)["result"]
    assert replay == {**posted, "idempotent_replay": True}
    assert _sizes(db) == after
    error = _mcp({**payload, "bank_account_id": other_bank})
    assert error["error"]["code"] == "DUPLICATE_ENTRY", error
    assert _sizes(db) == after


def test_http_approved_mismatch_rolls_back_and_corrected_draft_works(client, db, setup):
    payload, headers, _ = setup
    bad = {**payload, "amount": "225.00"}
    before = _sizes(db)
    draft = client.post(_ROUTE, json=bad, headers=headers, params={"dry_run": True})
    assert draft.status_code >= 400, draft.text
    assert _sizes(db) == before
    bad_direct = client.post(_ROUTE, json=bad, headers=headers)
    assert bad_direct.status_code >= 400, bad_direct.text
    assert "confirm_token" not in bad_direct.json(), bad_direct.text
    assert _sizes(db) == before
    pending = client.post(_ROUTE, json=payload, headers=headers)
    assert pending.status_code == 202, pending.text
    corrected = pending.json()["confirm_token"]
    _approve(client, headers, corrected)
    posted = client.post(_ROUTE, json=payload, headers=headers, params={"confirm_token": corrected})
    assert posted.status_code == 200, posted.text
    assert _sizes(db)[:3] == tuple(n + 1 for n in before[:3])


def test_stdio_reconnect_recovers_committed_pair_without_original_receipt(client, db, setup, tmp_path):
    """真正子进程 JSON-RPC；模拟业务已提交但主调方丢弃正式回执。"""
    import sys
    from pathlib import Path
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    payload, headers, _ = setup
    before = _sizes(db)
    boot = (
        "import asyncio, sys; sys.path.insert(0, 'backend'); import workspace; "
        "workspace.get_db_path = lambda: sys.argv[1]; "
        "from mcp_server import server; asyncio.run(server.main())"
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", boot, db.get_bind().url.database],
        cwd=str(Path(__file__).resolve().parents[2]),
        env={"INVENTORY_WORKSPACE": str(tmp_path), "PYTHONUTF8": "1"},
    )

    async def bind_and_call(call):
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                listing = await session.list_tools()
                contracts = {t.name: t for t in listing.tools}
                assert _TOOL in contracts
                advertised = contracts[_TOOL].inputSchema
                assert advertised["properties"]["confirm_token"]["type"] == "string"
                assert "confirm_token" not in advertised["required"]
                assert "公司到账必须带本账本的 bank_account_id" in contracts["create_receipt"].description
                context = await session.call_tool("get_connection_context", {})
                identity = json.loads(context.content[0].text)["identity"]
                bound = await session.call_tool("set_current_account", {
                    "account_id": get_account_id(), "instance_id": identity["instance_id"],
                })
                assert not bound.isError, bound.content
                return await call(session)

    async def post_and_discard(session):
        draft = await session.call_tool(_TOOL, payload)
        assert not draft.isError, draft.content
        pending = json.loads(draft.content[0].text)
        assert pending["status"] == "pending_confirmation", pending
        assert _sizes(db) == before
        _approve(client, headers, pending["confirm_token"])
        assert _sizes(db) == before
        await session.call_tool(_TOOL, {**payload, "confirm_token": pending["confirm_token"]})
        # 不读取响应主体；下一会话仅拥有业务原始事实。

    asyncio.run(bind_and_call(post_and_discard))
    after = _sizes(db)
    assert after[:3] == tuple(n + 1 for n in before[:3])

    async def recover(session):
        return await session.call_tool(_TOOL, payload)

    retry = asyncio.run(bind_and_call(recover))
    assert not retry.isError, retry.content
    data = json.loads(retry.content[0].text)["result"]
    assert data["idempotent_replay"] is True
    assert db.query(models.Receipt).one().id == data["receipt_id"]
    assert _sizes(db) == after


def test_posting_failure_after_receipt_and_bank_flush_leaves_no_half_sale(client, db, setup, monkeypatch):
    from commands import cash_commands

    payload, headers, _ = setup
    before = _sizes(db)
    pending = client.post(_ROUTE, json=payload, headers=headers)
    assert pending.status_code == 202, pending.text
    token = pending.json()["confirm_token"]
    _approve(client, headers, token)

    def fail_posting(*args, **kwargs):
        from errors import BusinessError, ErrorCode
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "模拟收款凭证落账失败"})

    monkeypatch.setattr(cash_commands, "post_journal", fail_posting)
    failed = client.post(_ROUTE, json=payload, headers=headers, params={"confirm_token": token})
    assert failed.status_code >= 400, failed.text
    assert _sizes(db) == before
    assert db.get(models.BankAccount, payload["bank_account_id"]).balance_l4 == Decimal("0.00")

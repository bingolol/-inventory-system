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
from test_support.auth import test_auth_headers as authenticated_test_headers


_ROUTE = "/api/sales/no-invoice/with-company-receipt"
_TOOL = "create_no_invoice_sale_with_receipt"
_LEDGER_MODELS = (models.SaleOrder, models.Receipt, models.BankTransaction, AccountMove)


@pytest.fixture
def setup(client, db, monkeypatch):
    aid = get_account_id()
    # Both entry points use the same real, isolated browser session. The MCP
    # test host still verifies its token and account generation on every call.
    headers = {**make_headers(account_id=aid), **authenticated_test_headers(account_id=aid, db=db)}
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", headers["Authorization"].removeprefix("Bearer "))
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    ctx = tools.get_connection_context({})
    uid = next(book["ledger_uid"] for book in ctx["accounts"] if book["id"] == aid)
    tools.set_current_account({"account_id": aid, "instance_id": ctx["identity"]["instance_id"], "ledger_uid": uid})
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


def test_legacy_paid_error_routes_verified_full_receipt_to_one_card(client, db, setup):
    payload, headers, _ = setup
    payload["receipt_date"] = "2026-06-08"
    before = _sizes(db)

    def pending_tokens():
        response = client.get("/api/confirm/pending", headers=headers)
        assert response.status_code == 200
        return {item["confirm_token"] for item in response.json()["pending"]}

    initial_tokens = pending_tokens()
    legacy = "create_no_invoice_sale"
    tools_by_name = {t.name: t for t in asyncio.run(server.list_tools())}
    spec = tools_by_name[legacy]
    status = spec.inputSchema["properties"]["payment_status"]
    assert status["enum"] == ["unpaid", "pending"]
    assert _TOOL in spec.description and _TOOL in status["description"]
    assert "create_receipt" in spec.description
    assert "不另问口头确认" in tools_by_name[_TOOL].description

    for claimed in ("paid", "partial"):
        rejected = {**payload["sale"], "payment_status": claimed}
        error = asyncio.run(server.call_tool(legacy, deepcopy(rejected)))
        assert error.isError
        detail = json.loads(error.content[0].text)["error"]
        assert detail["data"]["field"] == "payment_status"
        guidance = detail["ai_instruction"]
        assert _TOOL in guidance and "create_receipt" in guidance
        for condition in ("已有销售单", "全额", "部分", "不猜", "只看"):
            assert condition in guidance
        assert _sizes(db) == before

    preview = _mcp({**payload, "dry_run": True})
    assert preview["sale_date"][:10] == payload["sale"]["business_date"]
    assert preview["receipt_date"][:10] == payload["receipt_date"]
    assert pending_tokens() == initial_tokens
    card = _mcp(payload)
    token = card["confirm_token"]
    try:
        assert token not in initial_tokens
        assert pending_tokens() == initial_tokens | {token}
        assert all(day in card["summary"] for day in ("2026-06-05", "2026-06-08"))
        assert _sizes(db) == before
    finally:
        client.delete(f"/api/confirm/{token}", headers=headers)
    assert pending_tokens() == initial_tokens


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
    other_account = client.post("/api/accounts", json={
        "name": "另一合成账本", "code": "other-confirmation-ledger", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county",
    })
    assert other_account.status_code == 200, other_account.text
    other_account = other_account.json()
    wrong_book = {**make_headers(account_id=other_account["id"]), "X-Ledger-UID": other_account["ledger_uid"]}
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
    assert changed["error"]["code"] == "CONFIRMATION_CARD_MISMATCH" and "confirm_token" not in changed
    different_facts = _mcp({**payload, "bank_account_id": other_bank})
    assert different_facts["error"]["code"] == "CONFIRMATION_CANDIDATE_CONFLICT", different_facts
    assert different_facts["error"]["data"]["state"] == "approved"
    assert token not in json.dumps(different_facts)
    # HTTP 用户可以批准，但不可以作为另一操作者执行 MCP 申请的原卡。
    wrong_operator = client.post(_ROUTE, json=payload, headers=headers, params={"confirm_token": token})
    assert wrong_operator.status_code == 409, wrong_operator.text
    assert wrong_operator.json()["error"]["code"] == "CONFIRMATION_CARD_MISMATCH"
    assert client.get(f"/api/confirm/{token}/status", headers=headers).json()["status"] == "approved"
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


def test_same_total_item_corrections_are_visible_and_still_need_fresh_approval(client, db, setup):
    original, headers, _ = setup
    original_id = original["sale"]["items"][0]["product_id"]
    original["sale"]["evidence"] = "虚构凭据备注不应进入确认明细"
    original["sale"]["notes"] = "虚构私人备注不应进入确认明细"
    product_name = "虚构网络布线配件"
    replacement_id, _ = api_create_product(
        client, headers, name=product_name, track_inventory=False, category="配件")
    before = _sizes(db)
    initial = _mcp(original)
    initial_token = initial["confirm_token"]
    _approve(client, headers, initial_token)

    corrected = deepcopy(original)
    # 故意沿用同一个键来证明参数快照校验：令牌不得只绑定总额或幂等键。
    corrected["sale"]["items"] = [
        {"product_id": replacement_id, "quantity": 1, "gross_unit_price": "226.00"},
    ]
    wrong = _mcp({**corrected, "confirm_token": initial_token})
    assert wrong["error"]["code"] == "CONFIRMATION_CARD_MISMATCH" and initial_token not in json.dumps(wrong)
    blocked = _mcp(corrected)
    assert blocked["error"]["code"] == "CONFIRMATION_CANDIDATE_CONFLICT"
    assert blocked["error"]["data"]["state"] == "approved" and initial_token not in json.dumps(blocked)
    assert client.get(f"/api/confirm/{initial_token}/status", headers=headers).json()["status"] == "approved"
    assert _sizes(db) == before
    assert client.delete(f"/api/confirm/{initial_token}", headers=headers).status_code == 200

    invalidated = _mcp({**original, "confirm_token": initial_token})
    assert invalidated["error"]["code"] == "CONFIRMATION_CARD_MISMATCH"
    changed_product = _mcp(corrected)
    second_token = changed_product["confirm_token"]
    assert changed_product["status"] == "pending_confirmation" and second_token != initial_token
    assert f"#{original_id}：" in initial["summary"]
    assert initial["summary"].count("2026-06-05") == 1
    assert f"「{product_name}」#{replacement_id}：1×226元" in changed_product["summary"]
    assert _sizes(db) == before

    revised = deepcopy(corrected)
    revised["sale"]["items"][0].update(quantity=3, gross_unit_price="75.333333")
    draft = _mcp({**revised, "dry_run": True})
    http = client.post(_ROUTE, json=revised, headers=headers, params={"dry_run": True})
    assert http.status_code == 200, http.text
    assert draft["items"] == http.json()["items"] == [{
        "product_id": replacement_id, "product_name": product_name,
        "quantity": 3, "gross_unit_price": "75.333333",
    }]
    wrong = _mcp({**revised, "confirm_token": second_token})
    assert wrong["error"]["code"] == "CONFIRMATION_CARD_MISMATCH" and second_token not in json.dumps(wrong)
    blocked = _mcp(revised)
    assert blocked["error"]["code"] == "CONFIRMATION_CANDIDATE_CONFLICT"
    assert blocked["error"]["data"]["state"] == "pending" and second_token not in json.dumps(blocked)
    assert client.get(f"/api/confirm/{second_token}/status", headers=headers).json()["status"] == "pending"
    assert _sizes(db) == before
    assert client.delete(f"/api/confirm/{second_token}", headers=headers).status_code == 200
    final_pending = _mcp(revised)
    third_token = final_pending["confirm_token"]
    assert third_token not in (initial_token, second_token)
    assert final_pending["summary"] == draft["approval_summary"] == http.json()["approval_summary"]
    assert len({initial["summary"], changed_product["summary"], final_pending["summary"]}) == 3
    assert all("含税全款 226.00 元" in row["summary"] for row in (initial, changed_product, final_pending))
    assert "3×75.333333元" in final_pending["summary"]
    visible_items = json.dumps(draft["items"], ensure_ascii=False) + final_pending["summary"]
    assert "虚构凭据备注" not in visible_items and "虚构私人备注" not in visible_items
    assert "00000000000001" not in visible_items
    assert _sizes(db) == before

    for obsolete in (initial_token, second_token):
        assert client.get(f"/api/confirm/{obsolete}/status", headers=headers).json()["status"] == "not_found"
    _approve(client, headers, third_token)
    posted = _mcp({**revised, "confirm_token": third_token})["result"]
    after = _sizes(db)
    assert after[:3] == tuple(n + 1 for n in before[:3])
    replay = _mcp({**revised, "confirm_token": third_token})["result"]
    assert replay["sale_id"] == posted["sale_id"] and _sizes(db) == after


def test_long_approval_card_links_all_items_to_preview_and_exposes_omissions(client, db, setup):
    payload, headers, _ = setup
    products = [api_create_product(
        client, headers, name=f"虚构条目{i}" + "长" * 30, track_inventory=False, category="服务",
    )[0] for i in range(7)]
    payload["amount"] = "6.00"
    payload["sale"]["items"] = [{
        "product_id": id_, "quantity": 1, "gross_unit_price": "1.00",
    } for id_ in products[:6]]
    before = _sizes(db)
    first = _mcp({**payload, "dry_run": True})
    assert [row["product_id"] for row in first["items"]] == products[:6]
    assert all(row["gross_unit_price"] == "1" for row in first["items"])
    summary = first["approval_summary"]
    assert len(summary) <= 500 and "另 3 项见预演" in summary
    assert f"#{products[0]}：" in summary and f"#{products[5]}：" not in summary

    changed = deepcopy(payload)
    changed["sale"]["items"][-1]["product_id"] = products[-1]
    second = _mcp({**changed, "dry_run": True})
    assert second["amount"] == first["amount"] == "6.00"
    assert second["items"][-1]["product_id"] == products[-1]
    # 换的是折叠后的条目：所有明细在预演可见，卡片也不能仍然字节相同。
    assert second["approval_summary"] != summary
    assert first["items_check_code"] != second["items_check_code"]
    assert first["items_check_code"] in summary
    assert second["items_check_code"] in second["approval_summary"]
    assert _sizes(db) == before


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


@pytest.mark.parametrize("valid_receipt_day", ["2026-06-05", "2026-06-08"])
def test_early_receipt_rejected_before_approval_or_posting(client, db, setup, valid_receipt_day):
    payload, headers, _ = setup
    payload["receipt_date"] = valid_receipt_day
    early = {**payload, "receipt_date": "2026-05-29"}
    before = _sizes(db)

    def pending_tokens():
        response = client.get("/api/confirm/pending", headers=headers)
        assert response.status_code == 200
        return {item["confirm_token"] for item in response.json()["pending"]}

    initial_tokens = pending_tokens()
    for args in ({"dry_run": True}, {}):
        response = client.post(_ROUTE, json=early, headers=headers, params=args)
        assert response.status_code >= 400, response.text
        assert "到账日早于销售日" in response.text and "预收款" in response.text
        assert "confirm_token" not in response.json()
        mcp = asyncio.run(server.call_tool(_TOOL, deepcopy({**early, **args})))
        assert mcp.isError
        error = json.loads(mcp.content[0].text)["error"]
        assert error["data"]["field"] == "receipt_date"
        assert "预收款" in error["ai_instruction"]
    assert pending_tokens() == initial_tokens
    assert _sizes(db) == before

    preview = client.post(_ROUTE, json=payload, headers=headers, params={"dry_run": True})
    assert preview.status_code == 200, preview.text
    pending = client.post(_ROUTE, json=payload, headers=headers)
    assert pending.status_code == 202, pending.text
    token = pending.json()["confirm_token"]
    _approve(client, headers, token)

    # 带已批准令牌时路由跳过预演，正式命令自身也必须拒绝提前到账。
    approved_early = client.post(_ROUTE, json=early, headers=headers, params={"confirm_token": token})
    assert approved_early.status_code >= 400, approved_early.text
    assert "到账日早于销售日" in approved_early.text
    assert _sizes(db) == before
    assert db.get(models.BankAccount, payload["bank_account_id"]).balance_l4 == Decimal("0.00")

    posted = client.post(_ROUTE, json=payload, headers=headers, params={"confirm_token": token})
    assert posted.status_code == 200, posted.text
    assert _sizes(db)[:3] == tuple(n + 1 for n in before[:3])
    assert db.get(models.Receipt, posted.json()["receipt_id"]).receipt_date_l1.date().isoformat() == valid_receipt_day


def test_stdio_reconnect_recovers_committed_pair_without_original_receipt(client, db, setup, tmp_path):
    """真正子进程 JSON-RPC；模拟业务已提交但主调方丢弃正式回执。"""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    from instance_identity import get_runtime_identity
    from test_support.mcp_stdio import isolated_mcp_parameters

    payload, headers, other_bank = setup
    before = _sizes(db)
    params = isolated_mcp_parameters(db, headers, tmp_path)

    async def bind_and_call(call, *, verify_unbound=False):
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
                context = json.loads(context.content[0].text)
                assert context["identity"] == get_runtime_identity()
                assert context["current_account"] is None
                if verify_unbound:
                    denied = await session.call_tool(_TOOL, payload)
                    assert denied.isError
                    assert json.loads(denied.content[0].text)["error"]["code"] == "ACCOUNT_SELECTION_REQUIRED"
                    assert _sizes(db) == before
                aid = get_account_id()
                ledger_uid = next(book["ledger_uid"] for book in context["accounts"] if book["id"] == aid)
                bound = await session.call_tool("set_current_account", {
                    "account_id": aid, "instance_id": context["identity"]["instance_id"], "ledger_uid": ledger_uid,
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
        wrong = await session.call_tool(_TOOL, {**payload, "bank_account_id": other_bank,
                                              "confirm_token": pending["confirm_token"]})
        assert wrong.isError
        assert json.loads(wrong.content[0].text)["error"]["code"] == "CONFIRMATION_CARD_MISMATCH"
        assert _sizes(db) == before
        envelope = await session.call_tool(_TOOL, {**payload, "confirm_token": pending["confirm_token"]})
        if envelope.isError:
            assert _sizes(db) == before, "failed formal submission must not leave a partial business"
        assert not envelope.isError, envelope.content[0].text
        # 不向后续会话保留响应主体；下一会话仅拥有业务原始事实。

    asyncio.run(bind_and_call(post_and_discard, verify_unbound=True))
    after = _sizes(db)
    assert after[:3] == tuple(n + 1 for n in before[:3])
    aid = get_account_id()
    order = db.query(models.SaleOrder).one()
    receipt = db.query(models.Receipt).one()
    bank = db.query(models.BankTransaction).one()
    assert order.total_price_l1 == receipt.amount_l1 == bank.amount_l1 == Decimal("226.00")
    assert order.payment_status == "paid" and receipt.settled_entity_id == order.id
    assert receipt.bank_transaction_id == bank.id and bank.bank_account_id == payload["bank_account_id"]
    def creation_logs():
        db.expire_all()
        sale_log = db.query(models.OperationLog).filter_by(
            account_id=aid, entity_type="sale_order", entity_id=order.id, operation="create").one()
        receipt_log = db.query(models.OperationLog).filter_by(
            account_id=aid, entity_type="receipt", entity_id=receipt.id, operation="create").one()
        assert sale_log.operator == receipt_log.operator == "ai"
        return sale_log.id, receipt_log.id
    audit_ids = creation_logs()

    async def recover(session):
        return await session.call_tool(_TOOL, payload)

    retry = asyncio.run(bind_and_call(recover))
    assert not retry.isError, retry.content
    data = json.loads(retry.content[0].text)["result"]
    assert data["idempotent_replay"] is True
    assert db.query(models.Receipt).one().id == data["receipt_id"]
    assert _sizes(db) == after
    assert creation_logs() == audit_ids


def test_posting_failure_after_receipt_and_bank_flush_leaves_no_half_sale(client, db, setup, monkeypatch):
    from commands import receipt_commands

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

    monkeypatch.setattr(receipt_commands, "post_journal", fail_posting)
    failed = client.post(_ROUTE, json=payload, headers=headers, params={"confirm_token": token})
    assert failed.status_code >= 400, failed.text
    assert _sizes(db) == before
    assert db.get(models.BankAccount, payload["bank_account_id"]).balance_l4 == Decimal("0.00")


def test_atomic_original_receipt_is_not_rewritten_after_formal_receipt_reversal(client, db, setup):
    payload, headers, _ = setup
    pending = _mcp(payload)
    _approve(client, headers, pending["confirm_token"])
    first = _mcp({**payload, "confirm_token": pending["confirm_token"]})["result"]
    assert first["current"]["sale"]["posting_status"] == "posted"
    assert first["current"]["receipt"]["is_reversed"] is False
    reversed_response = client.post(f"/api/receipts/{first['receipt_id']}/reverse", headers=headers)
    assert reversed_response.status_code == 200, reversed_response.text
    after_reversal = _sizes(db)
    repeat = _mcp(payload)["result"]
    for key in ("sale_id", "receipt_id", "bank_transaction_id", "amount"):
        assert repeat[key] == first[key]
    assert repeat["idempotent_replay"] is True
    assert repeat["current"]["receipt"]["is_reversed"] is True
    assert repeat["current"]["receipt"]["posting_status"] == "reversed"
    assert repeat["current"]["sale"]["payment_status"] == "unpaid"
    assert repeat["current"]["sale"]["posting_status"] == "posted"
    assert _sizes(db) == after_reversal
    audit = db.query(models.OperationLog).filter_by(
        entity_type="sale_order", entity_id=first["sale_id"], operation="record_atomic_receipt_request").one()
    assert "current" not in audit.business_source["original"]
    assert audit.business_source["original"]["receipt_id"] == first["receipt_id"]


def test_mcp_presented_confirmation_is_not_approval_or_unexpired_authority(client, db, setup, monkeypatch):
    """Routing via the envelope token still requires the real confirmation gate."""
    from types import SimpleNamespace
    from commands.orders._no_invoice_sale import CreateNoInvoiceSaleHandler
    from helpers import guarded_test_engine
    from tests.integration.test_ledger_identity import _physical_snapshot, _sdk

    payload, headers, other_bank = setup
    pending = _mcp(payload)
    assert pending["status"] == "pending_confirmation", pending
    token = pending["confirm_token"]
    engine = guarded_test_engine(db)
    reached = []
    original = CreateNoInvoiceSaleHandler.handle

    def observe_handle(self, command, session):
        reached.append(session.get_nested_transaction() is not None)
        return original(self, command, session)

    monkeypatch.setattr(CreateNoInvoiceSaleHandler, "handle", observe_handle)
    before = _physical_snapshot(engine)
    failed, waiting = _sdk(_TOOL, {**payload, "confirm_token": token})
    assert not failed and waiting["status"] == "pending_confirmation" and waiting["confirm_token"] == token
    assert not reached and _physical_snapshot(engine) == before
    _approve(client, headers, token)
    approved = _physical_snapshot(engine)
    failed, mismatch = _sdk(_TOOL, {**payload, "bank_account_id": other_bank, "confirm_token": token})
    assert failed and mismatch["error"]["code"] == "CONFIRMATION_CARD_MISMATCH", mismatch
    assert not reached and _physical_snapshot(engine) == approved

    # Advance only the confirmation module's clock; the persisted real card,
    # authenticated principal and production 30-minute TTL remain unchanged.
    now = confirmation.time.time()
    with monkeypatch.context() as clock:
        clock.setattr(confirmation, "time", SimpleNamespace(time=lambda: now + confirmation.TOKEN_TTL + 1))
        failed, expired = _sdk(_TOOL, {**payload, "confirm_token": token})
        assert failed and expired["error"]["code"] == "CONFIRMATION_CARD_MISMATCH", expired
    assert not reached and _physical_snapshot(engine) == approved


@pytest.mark.parametrize("path", ["master-data", "sale-with-receipt"])
def test_preview_validates_actual_undeclared_effect_before_rollback(client, db, setup, monkeypatch, path):
    """A real extra business-table write cannot be hidden by the preview SAVEPOINT."""
    import database
    from helpers import guarded_test_engine
    from commands.orders._no_invoice_sale import CreateNoInvoiceSaleHandler
    from commands.product_commands import CreateProductHandler
    from tests.integration.test_ledger_identity import _physical_snapshot, _sdk
    from helpers import uniq

    payload, headers, _ = setup
    customer_id = payload["sale"]["customer_id"]
    if path == "master-data":
        handler = CreateProductHandler
        tool_name = "add_product"
        args = {"name": uniq("合成预演主数据"), "sku": uniq("PREVIEW-PROOF"),
                "category": "服务", "unit": "个", "track_inventory": False}
        failed, preview = _sdk(tool_name, {**args, "dry_run": True})
        assert not failed and preview["dry_run"], preview
    else:
        handler = CreateNoInvoiceSaleHandler
        tool_name = _TOOL
        args = payload
        failed, preview = _sdk(tool_name, {**args, "dry_run": True})
        assert not failed and preview["dry_run"], preview
        pending = _mcp(args)
        assert pending["status"] == "pending_confirmation"
        _approve(client, headers, pending["confirm_token"])
    engine = guarded_test_engine(db)
    before = _physical_snapshot(engine, omit=("pending_command_confirms",))
    original = handler.handle
    reached = []

    def faulty_handle(self, command, session):
        assert session.get_bind() is database.get_engine() is engine
        result = original(self, command, session)
        customer = session.get(models.Customer, customer_id)
        assert customer.account_id == command.account_id
        customer.notes = "合成故障：未声明的客户写入"
        session.flush()
        reached.append((customer.id, session.get_nested_transaction() is not None))
        return result

    def assert_undeclared_customer(result):
        error = result["error"]
        assert error["code"] == "RULE_VIOLATION", error
        assert error["data"]["stage"] == "pre_commit", error
        assert any(v["field"] == "customers" and v["rule_id"] == "UNDECLARED_OR_AMBIGUOUS_EFFECT"
                   for v in error["data"]["violations"]), error

    monkeypatch.setattr(handler, "handle", faulty_handle)
    execution = {**args}
    if path == "sale-with-receipt":
        execution["confirm_token"] = pending["confirm_token"]
    # Even with an approved token, explicit dry_run must only enter the trial
    # SAVEPOINT. The token is not consumed and all business/audit rows roll back.
    failed, preview = _sdk(tool_name, {**execution, "dry_run": True})
    assert failed, preview
    assert_undeclared_customer(preview)
    assert reached == [(customer_id, True)]
    assert _physical_snapshot(engine, omit=("pending_command_confirms",)) == before
    if path == "sale-with-receipt":
        status = client.get(f"/api/confirm/{pending['confirm_token']}/status", headers=headers)
        assert status.status_code == 200 and status.json()["status"] == "approved", status.text
    else:
        assert path == "master-data" and tool_name == "add_product"

    # This second injection must reach the real root write, not another trial
    # that would merely prove the preview gate again.
    failed, result = _sdk(tool_name, execution)
    assert failed, result
    assert_undeclared_customer(result)
    assert reached == [(customer_id, True), (customer_id, False)]
    after = _physical_snapshot(engine, omit=("pending_command_confirms",))
    before_tables, after_tables = dict(before), dict(after)
    old_logs, actual_logs = before_tables.pop("operation_logs"), after_tables.pop("operation_logs")
    assert after_tables == before_tables
    # Only the root rejection recorder's deliberately separate audit survives.
    assert len(actual_logs) == len(old_logs) + 1 and actual_logs[:-1] == old_logs
    log = dict(zip((c.key for c in models.OperationLog.__table__.columns), actual_logs[-1], strict=True))
    assert log["id"] > max(row[0] for row in old_logs)
    assert (log["account_id"], log["operation"], log["entity_type"], log["entity_id"], log["operator"]) == (
        int(headers["X-Account-ID"]), "failed", "pre_commit_check", 0, "ai")
    assert "RULE_VIOLATION" in log["detail"] and "整笔回滚" in log["detail"]
    assert log["business_source"] is None and log["created_at"] is not None

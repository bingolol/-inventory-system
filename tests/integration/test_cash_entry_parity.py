"""收付款录入：HTTP 与 MCP 必须遵守同一输入契约和业务结果。"""
import uuid

import pytest

from errors import BusinessError, ErrorCode
from factories import api_create_customer, api_create_product, api_create_sale
from helpers import get_entity_id, make_headers
from mcp_server import tools
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from test_support.ledger_binding import discovered_test_selection

HEADERS = make_headers(operator="user")
BUSINESS_DATE = "2026-09-10"


@pytest.fixture
def authenticated_cash_mcp(client, fresh_tables, db, monkeypatch):
    """Sign the real synthetic MCP host into this test's fresh book; restore all scope."""
    from collections import defaultdict
    from instance_identity import get_runtime_identity
    from mcp_server import account_context
    from routers import auth
    from test_support.auth import ensure_test_admin, login_test_mcp_host

    monkeypatch.delenv("INVENTORY_MCP_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    # Authentication failure remains real; the new host must not inherit scope.
    with pytest.raises(BusinessError) as denied:
        tools.get_connection_context({})
    assert denied.value.code is ErrorCode.AUTH_REQUIRED
    # Each fresh database is a separate synthetic installation; the in-process
    # limiter otherwise counts unrelated reinstalls against the same test username.
    # The real login still executes its normal rate check against this case.
    monkeypatch.setattr(auth, "_login_attempts", defaultdict(list))
    ensure_test_admin(db, account_id=1)
    login_test_mcp_host(client, get_runtime_identity()["instance_id"])
    assert tools.get_connection_context({})["current_account"] is None
    yield


@pytest.fixture(autouse=True)
def _clean_db(authenticated_cash_mcp):
    """Each case gets its own fresh book and a genuine, unselected MCP login."""
    yield


def _set_account():
    identity = tools.get_connection_context({})["identity"]
    selection = discovered_test_selection(tools, {
        "account_id": 1,
        "instance_id": identity["instance_id"],
    })
    selected = tools.set_current_account(selection)
    assert selected["current_account"]["id"] == selection["account_id"]
    assert selected["current_account"]["ledger_uid"] == selection["ledger_uid"]


def _tag():
    return uuid.uuid4().hex[:10]


def _create_expense(client, amount="100.00"):
    response = client.post("/api/expenses", headers=HEADERS, json={
        "category": "办公用品",
        "functional_category": "管理费用",
        "amount": amount,
        "expense_date": BUSINESS_DATE,
        "payment_method": "company",
        "description": f"收付款契约费用-{_tag()}",
    })
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _create_sale(client):
    product_id, _ = api_create_product(
        client, HEADERS, name=f"收付款契约服务-{_tag()}", track_inventory=False)
    customer_name = f"收付款契约客户-{_tag()}"
    _customer_id, _customer = api_create_customer(
        client, HEADERS, name=customer_name)
    sale_id, _ = api_create_sale(
        client, HEADERS, product_id, _customer_id, tax_rate=0,
        business_date=BUSINESS_DATE, counterparty_name=customer_name,
        buyer_name=customer_name)
    return sale_id


def _payment_payload(expense_id, **overrides):
    payload = {
        "payment_type": "expense",
        "related_entity_type": "expense",
        "related_entity_id": expense_id,
        "amount": "40.00",
        "withholding_tax_amount": "0.00",
        "payment_method": "company",
        "payment_date": f"{BUSINESS_DATE}T12:00:00",
        "description": f"HTTP付款-{_tag()}",
    }
    payload.update(overrides)
    return payload


def _receipt_payload(sale_id, **overrides):
    payload = {
        "sale_order_id": sale_id,
        "amount": "40.00",
        "receipt_method": "company",
        "receipt_date": f"{BUSINESS_DATE}T12:00:00",
        "description": f"HTTP收款-{_tag()}",
    }
    payload.update(overrides)
    return payload


def _mcp_payload(kind, entity_id, **overrides):
    if kind == "payment":
        payload = _payment_payload(entity_id, amount=40.00,
                                   payment_date=BUSINESS_DATE,
                                   description=f"MCP付款-{_tag()}")
    else:
        payload = _receipt_payload(entity_id, amount=40.00,
                                   receipt_date=BUSINESS_DATE,
                                   description=f"MCP收款-{_tag()}")
    payload.update(overrides)
    return payload


def _call_mcp(kind, payload):
    return tools.create_payment(payload) if kind == "payment" else tools.create_receipt(payload)


def _mcp_error(kind, payload):
    with pytest.raises(BusinessError) as caught:
        _call_mcp(kind, payload)
    return caught.value


def _error(response):
    body = response.json()
    if isinstance(body.get("error"), dict):
        return body["error"]
    entity = body.get("entity") or {}
    if isinstance(entity.get("error"), dict):
        return entity["error"]
    raise AssertionError(body)


def _count(client, kind):
    path = "/api/payments" if kind == "payment" else "/api/receipts"
    return client.get(path, headers=HEADERS).json()["total"]


def _move_count(client):
    return client.get("/api/finance/journal/moves", headers=HEADERS).json()["total"]


def _close_period(client):
    response = client.post("/api/finance/month-close", headers=HEADERS,
                           json={"period": "2026-09", "require_confirm": False})
    assert response.status_code == 200, response.text


def _seed_bank(client):
    response = client.post("/api/bank-accounts", headers=HEADERS, json={
        "bank_name": "收付款契约银行",
        "account_number": f"TEST-{_tag()}",
        "balance": 0,
    })
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/bank-transactions", headers=HEADERS, json={
        "bank_account_id": bank_id,
        "transaction_type": "inflow",
        "amount": "1000.00",
        "transaction_date": "2026-01-01T00:00:00",
        "description": "收付款契约测试资金",
    })
    assert response.status_code == 200, response.text
    return bank_id


def _signature(db, move_id):
    rows = (db.query(AccountMoveLine, LedgerAccount.code)
            .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
            .filter(AccountMoveLine.move_id == move_id)
            .order_by(AccountMoveLine.id.asc()).all())
    return sorted((code, str(line.debit_l2), str(line.credit_l2))
                  for line, code in rows)


class Test收付款缺字段两个入口一致:
    @pytest.mark.parametrize("kind,field", [
        ("payment", "payment_date"),
        ("payment", "payment_method"),
        ("payment", "withholding_tax_amount"),
        ("payment", "amount"),
        ("receipt", "receipt_date"),
        ("receipt", "receipt_method"),
        ("receipt", "amount"),
    ])
    def test_同一缺项返回同一错误码且不写库(self, client, db, kind, field):
        entity_id = _create_expense(client) if kind == "payment" else _create_sale(client)
        http_payload = (_payment_payload(entity_id) if kind == "payment"
                        else _receipt_payload(entity_id))
        http_payload.pop(field)
        path = "/api/payments" if kind == "payment" else "/api/receipts"
        before = _count(client, kind)
        response = client.post(path, headers=HEADERS, json=http_payload)

        _set_account()
        mcp_payload = _mcp_payload(kind, entity_id)
        mcp_payload.pop(field)
        error = _mcp_error(kind, mcp_payload)

        assert response.status_code == 422, response.text
        assert _error(response)["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value
        assert error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert _count(client, kind) == before


class Test收付款零金额与预演:
    @pytest.mark.parametrize("kind", ["payment", "receipt"])
    def test_显式零金额被拒绝且不写库(self, client, db, kind):
        entity_id = _create_expense(client) if kind == "payment" else _create_sale(client)
        payload = (_payment_payload(entity_id, amount="0") if kind == "payment"
                   else _receipt_payload(entity_id, amount="0"))
        path = "/api/payments" if kind == "payment" else "/api/receipts"
        response = client.post(path, headers=HEADERS, json=payload)
        assert response.status_code == 422, response.text
        assert _error(response)["code"] == ErrorCode.VALIDATION_ERROR.value

        _set_account()
        error = _mcp_error(kind, _mcp_payload(kind, entity_id, amount=0))
        assert error.code is ErrorCode.VALIDATION_ERROR
        assert _count(client, kind) == 0

    @pytest.mark.parametrize("kind", ["payment", "receipt"])
    def test_dry_run不跳过付款方式和金额校验(self, client, db, kind):
        entity_id = _create_expense(client) if kind == "payment" else _create_sale(client)
        _set_account()
        method = "payment_method" if kind == "payment" else "receipt_method"
        invalid = _mcp_error(kind, _mcp_payload(
            kind, entity_id, dry_run=True, **{method: "cash"}))
        zero = _mcp_error(kind, _mcp_payload(kind, entity_id, dry_run=True, amount=0))
        assert invalid.code is ErrorCode.VALIDATION_ERROR
        assert zero.code is ErrorCode.VALIDATION_ERROR
        assert _count(client, kind) == 0
    def test_dry_run不跳过个人垫付人校验(self, client, db):
        expense_id = _create_expense(client)
        _set_account()
        error = _mcp_error("payment", _mcp_payload(
            "payment", expense_id, dry_run=True,
            payment_method="private_advance", advancer_name=None,
            bank_account_id=None))
        assert error.code is ErrorCode.VALIDATION_ERROR
        assert "垫付人" in error.message
        assert _count(client, "payment") == 0


class Test收付款月结与正常入账:
    @pytest.mark.parametrize("kind", ["payment", "receipt"])
    def test_已月结期间两个入口一致拒绝(self, client, db, kind):
        # Seed a genuinely balanced opening bank before any business; a bare
        # statement inflow is not a GL entry and correctly blocks month close.
        from tests.integration.test_payment_installments import _seed_bank as seed_opening_bank
        bank_id = seed_opening_bank(client)
        entity_id = _create_expense(client) if kind == "payment" else _create_sale(client)
        _close_period(client)
        before = (_count(client, kind), _move_count(client))
        payload = (_payment_payload(entity_id, bank_account_id=bank_id) if kind == "payment"
                   else _receipt_payload(entity_id, bank_account_id=bank_id))
        path = "/api/payments" if kind == "payment" else "/api/receipts"
        response = client.post(path, headers=HEADERS, json=payload)
        assert response.status_code == 409, response.text
        assert _error(response)["code"] == ErrorCode.PERIOD_CLOSED.value

        _set_account()
        error = _mcp_error(kind, _mcp_payload(kind, entity_id, dry_run=True, bank_account_id=bank_id))
        assert error.code is ErrorCode.PERIOD_CLOSED
        assert error.data["period"] == "2026-09"
        assert (_count(client, kind), _move_count(client)) == before

    @pytest.mark.parametrize("kind", ["payment", "receipt"])
    def test_正常录入生成相同凭证行(self, client, db, kind):
        first = _create_expense(client) if kind == "payment" else _create_sale(client)
        second = _create_expense(client) if kind == "payment" else _create_sale(client)
        bank_id = _seed_bank(client)
        path = "/api/payments" if kind == "payment" else "/api/receipts"
        http_payload = (_payment_payload(first, bank_account_id=bank_id) if kind == "payment"
                        else _receipt_payload(first, bank_account_id=bank_id))
        response = client.post(path, headers=HEADERS, json=http_payload)
        assert response.status_code == 200, response.text
        http_id = get_entity_id(response.json())

        _set_account()
        result = _call_mcp(kind, _mcp_payload(
            kind, second, **({"bank_account_id": bank_id} if bank_id else {})))
        assert result["ok"] is True, result
        mcp_id = result["result"]["entity_id"]

        source_type = "payment" if kind == "payment" else "receipt"
        moves = (db.query(AccountMove)
                 .filter(AccountMove.source_type == source_type,
                         AccountMove.source_id.in_([http_id, mcp_id]))
                 .all())
        assert len(moves) == 2, [move.id for move in moves]
        assert _signature(db, moves[0].id) == _signature(db, moves[1].id)

class Test执行中失败不留半笔:
    @pytest.mark.parametrize("entry", ["http", "mcp"])
    def test_付款过账失败时整笔回滚(self, client, db, entry, monkeypatch):
        expense_id = _create_expense(client)
        bank_id = _seed_bank(client)
        payments_before = _count(client, "payment")
        moves_before = _move_count(client)
        from commands import payment_commands

        def reject_voucher(*args):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR, data={"details": "测试强制拒绝付款凭证"})
        monkeypatch.setattr(payment_commands, "post_journal", reject_voucher)
        if entry == "http":
            response = client.post("/api/payments", headers=HEADERS,
                                   json=_payment_payload(expense_id, bank_account_id=bank_id))
            assert response.status_code == 422, response.text
            assert _error(response)["code"] == ErrorCode.VALIDATION_ERROR.value
        else:
            _set_account()
            error = _mcp_error("payment", _mcp_payload("payment", expense_id, bank_account_id=bank_id))
            assert error.code is ErrorCode.VALIDATION_ERROR
            assert "测试强制拒绝付款凭证" in error.message
        assert _count(client, "payment") == payments_before
        assert _move_count(client) == moves_before


class Test收付款工具不得改写或丢弃入参:
    @pytest.mark.parametrize("kind", ["payment", "receipt"])
    def test_调用方字典不被修改(self, client, db, kind):
        entity_id = _create_expense(client) if kind == "payment" else _create_sale(client)
        _set_account()
        payload = _mcp_payload(kind, entity_id, dry_run=True, bank_account_id=_seed_bank(client))
        snapshot = dict(payload)
        _call_mcp(kind, payload)
        assert payload == snapshot

    def test_个人垫付付款信息必须透传(self, client, db):
        expense_id = _create_expense(client)
        _set_account()
        payload = _mcp_payload(
            "payment", expense_id, payment_method="private_advance",
            advancer_name="测试垫付人", bank_account_id=None)
        result = tools.create_payment(payload)
        assert result["ok"] is True, result
        data = result["result"]["data"]
        assert data["payment_method"] == "private_advance"
        assert data["advancer_name"] == "测试垫付人"
        assert data["personal_advance_id"] is not None
        counts = (_count(client, "payment"), _move_count(client))
        replay = tools.create_payment(payload)
        assert replay["ok"] is True and replay["result"]["_idempotent"] is True
        assert replay["result"]["entity_id"] == result["result"]["entity_id"]
        assert replay["result"]["data"]["personal_advance_id"] == data["personal_advance_id"]
        assert (_count(client, "payment"), _move_count(client)) == counts

    def test_收款方式必须透传(self, client, db):
        sale_id = _create_sale(client)
        _set_account()
        bank_id = _seed_bank(client)
        result = tools.create_receipt(_mcp_payload(
            "receipt", sale_id, receipt_method="company", bank_account_id=bank_id))
        assert result["ok"] is True, result
        assert result["result"]["data"]["receipt_method"] == "company"
        assert result["result"]["data"]["bank_account_id"] == bank_id

    def test_个人代收不得冒充垫付但可读旧收款(self, client, db):
        sale_id = _create_sale(client)
        _set_account()
        payload = _mcp_payload("receipt", sale_id, receipt_method="private_advance",
                               idempotency_key=_tag())
        for dry_run in (True, False):
            error = _mcp_error("receipt", {**payload, "dry_run": dry_run})
            assert error.code is ErrorCode.VALIDATION_ERROR
            assert "个人代收" in error.ai_instruction
            assert _count(client, "receipt") == 0

        # Static legacy record; no old live creation path is enabled or exercised.
        from datetime import datetime
        from decimal import Decimal
        from models import Receipt
        previous = Receipt(account_id=1, receipt_type="sale", settled_entity_type="sale_order",
                           settled_entity_id=sale_id, amount_l1=Decimal(str(payload["amount"])),
                           receipt_date_l1=datetime.fromisoformat(payload["receipt_date"]),
                           receipt_method="private_advance", idempotency_key=f'key:{payload["idempotency_key"]}')
        db.add(previous)
        db.commit()
        old_id = previous.id
        moves = _move_count(client)
        for dry_run in (True, False):
            error = _mcp_error("receipt", {**payload, "dry_run": dry_run})
            assert error.code is ErrorCode.DATA_INTEGRITY_ERROR
            assert _count(client, "receipt") == 1
            assert _move_count(client) == moves
        db.expire_all()
        historical = db.get(Receipt, old_id)
        assert historical is not None and historical.receipt_method == "private_advance"


class Test收付款工具契约:
    def test_付款必填集合与后端模型一致(self):
        template = next(item for item in tools.TOOL_TEMPLATES
                        if item["name"] == "create_payment")
        required = set(template["inputSchema"]["required"])
        assert {"payment_method", "withholding_tax_amount", "payment_date"} <= required
        properties = template["inputSchema"]["properties"]
        assert "default" not in properties["withholding_tax_amount"]
        assert {"advancer_name", "expense_allocations", "idempotency_key"} <= set(properties)

    def test_收款契约使用receipt_date和receipt_method(self):
        template = next(item for item in tools.TOOL_TEMPLATES
                        if item["name"] == "create_receipt")
        schema = template["inputSchema"]
        assert {"receipt_date", "receipt_method", "amount"} <= set(schema["required"])
        assert "payment_date" not in schema["properties"]
        assert "idempotency_key" in schema["properties"]


@pytest.mark.parametrize("kind", ["receipt", "payment"])
def test_http_company_never_defaults_to_first_bank_or_cash(client, db, kind):
    entity_id = _create_expense(client) if kind == "payment" else _create_sale(client)
    _seed_bank(client)
    actual_bank = _seed_bank(client)
    payload = (_payment_payload(entity_id) if kind == "payment" else _receipt_payload(entity_id))
    path = "/api/payments" if kind == "payment" else "/api/receipts"
    before = (_count(client, kind), _move_count(client))
    # Omitted account can only hit the read/validation path in the repaired handler.
    response = client.post(path, headers=HEADERS, json=payload)
    assert response.status_code == 422, response.text
    # 缺账户按入口各自的语义码：收款是真相源字段缺失，付款有专用码（模板自带「本次未新增付款」）
    detail = _error(response)
    expected_code = (ErrorCode.PAYMENT_BANK_FIELD_MISSING if kind == "payment"
                     else ErrorCode.TRUTH_SOURCE_FIELD_MISSING)
    assert detail["code"] == expected_code.value
    assert detail["data"]["field"] == "bank_account_id"
    assert (_count(client, kind), _move_count(client)) == before
    # The explicitly chosen second bank is preserved, not the first account.
    response = client.post(path, headers=HEADERS, json={**payload, "bank_account_id": actual_bank})
    assert response.status_code == 200, response.text
    from models import Payment, Receipt
    model = Payment if kind == "payment" else Receipt
    saved = db.get(model, get_entity_id(response.json()))
    assert saved.bank_account_id == actual_bank and saved.bank_transaction_id is not None

"""发票驱动采购/销售：HTTP 与 MCP 两个入口必须遵守同一业务契约。"""
import itertools

import pytest

from errors import BusinessError, ErrorCode
from factories import api_create_opening_stock
from helpers import get_account_id, get_entity_id, make_headers
from mcp_server import tools
from models import Invoice, InvoiceIntake
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

_SEQ = itertools.count(1)


def _set_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                              "instance_id": identity["instance_id"]})


def _product(client):
    response = client.post("/api/products", json={
        "name": "契约测试商品", "sku": f"PARITY-{next(_SEQ)}",
        "unit": "个", "purchase_price": 100, "sale_price": 100,
        "min_stock": 0, "track_inventory": True, "initial_stock": 0,
    }, headers=make_headers())
    assert response.status_code == 200, response.text
    product_id = get_entity_id(response.json())
    # 出库需要库存：期初存货走期初余额的 items（商品建档不再接受期初库存）
    api_create_opening_stock(client, make_headers(), [(product_id, 1000, "100.00")],
                             date="2026-08-01")
    return product_id


def _body(product_id, direction, **overrides):
    body = {
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": f"PARITY-{next(_SEQ)}", "direction": direction,
        "invoice_type": "ordinary", "tax_rate": 0.01,
        "amount_with_tax": 1010, "tax_amount": 10,
        "counterparty_name": "契约交易方", "seller_name": "契约交易方",
        "buyer_name": "契约交易方", "issue_date": "2026-10-08",
        "business_date": "2026-09-30", "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": 1000, "tax_rate": 0.01}],
        "sale_order_action": "auto_create" if direction == "out" else None,
        "purchase_order_action": "auto_create" if direction == "in" else None,
    }
    body.update(overrides)
    return body


def _mcp_body(product_id, direction, **overrides):
    date_key = "sale_date" if direction == "out" else "purchase_date"
    partner_key = "customer_name" if direction == "out" else "supplier_name"
    body = {
        partner_key: "契约交易方", date_key: "2026-09-30",
        "issue_date": "2026-10-08", "invoice_no": f"PARITY-{next(_SEQ)}",
        "invoice_type": "ordinary", "amount_with_tax": 1010, "tax_amount": 10,
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": 1000, "tax_rate": 0.01}],
    }
    body.update(overrides)
    return body


def _mcp_call(body, direction):
    function = (tools.create_sale_order_with_invoice if direction == "out"
                else tools.create_purchase_order_with_invoice)
    return function(body)


def _error(response):
    payload = response.json()
    if isinstance(payload.get("error"), dict):
        return payload["error"]
    return (payload.get("entity") or {}).get("error") or {}


def _mcp_error(body, direction):
    with pytest.raises(BusinessError) as caught:
        _mcp_call(body, direction)
    return caught.value


def _signature(db, move):
    rows = (db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
            .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
            .filter(AccountMoveLine.move_id == move.id).all())
    return sorted(rows)


def test_purchase_payment_method_is_identical_across_entries(client, db):
    product_id = _product(client)
    http_body = _body(product_id, "in")
    http_body.pop("payment_method")
    http_response = client.post("/api/invoices/quick", json=http_body, headers=make_headers())

    _set_account()
    mcp_body = _mcp_body(product_id, "in")
    mcp_body.pop("payment_method")
    mcp_error = _mcp_error(mcp_body, "in")

    assert _error(http_response)["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value, http_response.text
    assert mcp_error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING, mcp_error.code
    assert db.query(Invoice).count() == 0
    assert db.query(InvoiceIntake).count() == 0


@pytest.mark.parametrize("direction", ["in", "out"])
def test_business_date_is_identical_across_entries(client, db, direction):
    product_id = _product(client)
    http_body = _body(product_id, direction)
    http_body.pop("business_date")
    http_response = client.post("/api/invoices/quick", json=http_body, headers=make_headers())

    _set_account()
    mcp_body = _mcp_body(product_id, direction)
    mcp_body.pop("sale_date" if direction == "out" else "purchase_date")
    mcp_error = _mcp_error(mcp_body, direction)

    assert _error(http_response)["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value, http_response.text
    assert mcp_error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING, mcp_error.code
    assert db.query(Invoice).count() == 0
    assert db.query(InvoiceIntake).count() == 0


@pytest.mark.parametrize("direction", ["in", "out"])
def test_closed_period_is_rejected_before_either_entry_writes(client, db, direction):
    product_id = _product(client)
    seed = client.post("/api/invoices/quick", json=_body(product_id, "out"), headers=make_headers())
    assert seed.status_code == 200, seed.text
    closed = client.post("/api/finance/month-close",
                         json={"period": "2026-09", "require_confirm": False}, headers=make_headers())
    assert closed.status_code == 200, closed.text
    invoices_before = db.query(Invoice).count()
    intakes_before = db.query(InvoiceIntake).count()

    http_response = client.post("/api/invoices/quick", json=_body(product_id, direction), headers=make_headers())
    assert http_response.status_code == 409, http_response.text
    assert _error(http_response)["code"] == ErrorCode.PERIOD_CLOSED.value, http_response.text

    _set_account()
    mcp_error = _mcp_error(_mcp_body(product_id, direction), direction)
    assert mcp_error.code is ErrorCode.PERIOD_CLOSED, mcp_error.code
    assert db.query(Invoice).count() == invoices_before
    assert db.query(InvoiceIntake).count() == intakes_before


@pytest.mark.parametrize("direction", ["in", "out"])
def test_normal_entry_produces_same_journal_lines(client, db, direction):
    product_id = _product(client)
    http_response = client.post("/api/invoices/quick", json=_body(product_id, direction), headers=make_headers())
    assert http_response.status_code == 200, http_response.text

    _set_account()
    result = _mcp_call(_mcp_body(product_id, direction), direction)
    assert result["ok"] is True, result

    db.expire_all()
    # 期初余额本身也过一张凭证（借 1405 / 贷 4001），这里只比对两张发票凭证
    moves = [move for move in db.query(AccountMove).order_by(AccountMove.id.asc()).all()
             if move.source_type != "opening_balance"]
    assert len(moves) == 2, [move.id for move in moves]
    assert _signature(db, moves[0]) == _signature(db, moves[1])


def test_mcp_dry_run_still_requires_payment_method(client, db):
    product_id = _product(client)
    _set_account()
    body = _mcp_body(product_id, "in", dry_run=True)
    body.pop("payment_method")
    error = _mcp_error(body, "in")
    assert error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert db.query(Invoice).count() == 0
    assert db.query(InvoiceIntake).count() == 0


@pytest.mark.parametrize("direction", ["in", "out"])
def test_mcp_post_failure_leaves_no_intake_draft(client, db, direction):
    """入账失败不能留孤儿草稿：收件草稿与正式发票必须同生共死。

    明细指向不存在的商品时，票面判据全部通过、草稿先落库，直到入账那一步
    建发票才被判据拦下。两段写入若各占一个事务，草稿就留在收件箱里，AI 重试
    再生成一张，人工看到一串永远入不了账的残稿。草稿是过程物，不是业务事实，
    失败就该跟着回滚。
    """
    _set_account()
    missing_product = 987654321
    body = _mcp_body(missing_product, direction)
    error = _mcp_error(body, direction)
    assert error.code is ErrorCode.PRODUCT_NOT_FOUND, error.code

    db.expire_all()
    assert db.query(InvoiceIntake).count() == 0, "入账被拒后不该留下收件草稿"
    assert db.query(Invoice).count() == 0

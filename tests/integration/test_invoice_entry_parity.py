"""发票驱动采购/销售：HTTP 与 MCP 两个入口必须遵守同一业务契约。"""
import itertools

import pytest

import models
from enums import PurchasePurpose, TaxpayerType, UrbanTaxRateTier
from errors import BusinessError, ErrorCode
from factories import api_create_customer, api_create_opening_stock, api_create_product, api_create_supplier
from helpers import get_account_id, get_entity_id, make_headers
from mcp_server import account_context, tools
from models import Invoice, InvoiceIntake
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from test_support.auth import test_auth_headers as authenticated_test_headers

_SEQ = itertools.count(1)


@pytest.fixture(autouse=True)
def _real_invoice_sources(client, db, monkeypatch):
    """真实合成宿主登录与同账已存在往来方；不代替任何业务授权校验。"""
    aid = get_account_id()
    auth = authenticated_test_headers(account_id=aid, db=db)
    headers = {**make_headers(account_id=aid), **auth}
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", auth["Authorization"].removeprefix("Bearer "))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    # 原测试每例重建物理账套；旧选择的数字ID即使相同也不继承账套代际。
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    customer, _ = api_create_customer(client, headers, name="契约交易方")
    supplier, _ = api_create_supplier(client, headers, name="契约交易方")
    db.expire_all()
    assert db.query(models.Customer).filter_by(account_id=aid, id=customer, name="契约交易方").one()
    assert db.query(models.Supplier).filter_by(account_id=aid, id=supplier, name="契约交易方").one()
    db.rollback()


def _set_account():
    aid = get_account_id()
    context = tools.get_connection_context({})
    assert context["current_account"] is None
    selected = next(book for book in context["accounts"] if book["id"] == aid)
    result = tools.set_current_account({
        "account_id": aid, "instance_id": context["identity"]["instance_id"],
        "ledger_uid": selected["ledger_uid"],
    })
    assert result["current_account"]["id"] == aid
    assert result["current_account"]["ledger_uid"] == selected["ledger_uid"]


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
    if direction == "in":
        body["purpose"] = PurchasePurpose.RESALE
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
    if direction == "in":
        body["purpose"] = PurchasePurpose.RESALE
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


@pytest.mark.parametrize("direction", ["in", "out"])
def test_mcp_dry_run_still_requires_payment_method(client, db, direction):
    product_id = _product(client)
    _set_account()
    body = _mcp_body(product_id, direction, dry_run=True)
    body.pop("payment_method")
    error = _mcp_error(body, direction)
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


@pytest.mark.parametrize("direction", ["in", "out"])
def test_preview_checks_real_product_and_rolls_back(client, db, direction):
    _set_account()
    missing = _mcp_body(987654321, direction, dry_run=True)
    assert _mcp_error(missing, direction).code == ErrorCode.PRODUCT_NOT_FOUND

    body = _mcp_body(_product(client), direction)
    tables = (Invoice, InvoiceIntake, AccountMove, AccountMoveLine, models.PurchaseOrder,
              models.SaleOrder, models.StockMove, models.OperationLog, models.Customer,
              models.DocumentSequence)

    def snapshot():
        db.expire_all()
        return ([db.query(table).count() for table in tables],
                tools.list_inventory_balances({})["inventory"],
                [(seq.id, seq.last_number) for seq in db.query(models.DocumentSequence).all()])

    before = snapshot()
    preview = _mcp_call(dict(body, dry_run=True), direction)
    assert preview["preview_scope"] == "posting" and not preview["already_posted"]
    assert "invoice_id" not in preview
    assert snapshot() == before
    posted = _mcp_call(body, direction)
    assert not posted["already_posted"]
    for key in ({"invoice_no": body["invoice_no"].lower()}, {"intake_id": posted["intake_id"]}):
        status = tools.get_recording_status(key)
        assert status["status"] == "recorded" and status["invoice_id"] == posted["invoice_id"]
        assert status["related_order_id"] == posted["purchase_order_id" if direction == "in" else "sale_order_id"]
    after = snapshot()
    replay = _mcp_call(dict(body, dry_run=True, invoice_no=body["invoice_no"].lower()), direction)
    assert replay["already_posted"] and replay["invoice_id"] == posted["invoice_id"]
    assert snapshot() == after
    different = dict(body["items"][0], quantity=2, unit_price=500)
    assert _mcp_error(dict(body, dry_run=True, items=[different]), direction).code == ErrorCode.INTAKE_FACE_CONFLICT
    shifted = dict(body, dry_run=True)
    shifted["purchase_date" if direction == "in" else "sale_date"] = "2026-09-29"
    assert _mcp_error(shifted, direction).code == ErrorCode.INTAKE_FACE_CONFLICT
    conflict = _mcp_error(dict(body, dry_run=True, issue_date="2026-10-09"), direction)
    assert conflict.code == _mcp_error(dict(body, issue_date="2026-10-09"), direction).code
    assert snapshot() == after


def test_advance_purchase_must_go_through_intake_business(client, db):
    """个人垫付的采购不再走快捷建单：必须用发票原件走收件事实确认流程。

    快捷入口没有垫付人和垫付日字段，把个人垫付预演成普通应付会让账挂错对象。
    这里钉住闸门本身（拒绝 + 不落任何记录），垫付事实的正确登记路径由
    test_intake_business 系列覆盖。
    """
    from models import PersonalAdvance

    _set_account()
    body = _mcp_body(_product(client), "in", payment_method="private_advance",
                     advancer_name="测试垫付人", advance_date="2026-10-01")
    for dry_run in (True, False):
        err = _mcp_error(dict(body, dry_run=dry_run), "in")
        assert err.code == ErrorCode.VALIDATION_ERROR
        assert "个人垫付" in err.message and "发票原件" in err.message
        assert err.data["required_path"] == "intake_business"
    assert db.query(PersonalAdvance).count() == 0


def test_supplier_id_cannot_silently_override_or_ignore_name(client, db):
    _set_account()
    body = _mcp_body(_product(client), "in", supplier_id=99999991, dry_run=True)
    assert _mcp_error(body, "in").code == ErrorCode.SUPPLIER_NOT_FOUND


@pytest.mark.parametrize("fields", [{"items": [None]}, {"tax_amount": "NaN"},
                                    {"amount_with_tax": "1010.001"}, {"invoice_no": True}])
def test_invalid_face_returns_business_error_before_writing(client, db, fields):
    _set_account()
    body = _mcp_body(_product(client), "in", **fields)
    for dry_run in (True, False):
        assert _mcp_error(dict(body, dry_run=dry_run), "in").code == ErrorCode.INVOICE_FACE_INVALID
    assert not db.query(InvoiceIntake).count()


def test_recovery_distinguishes_suspended_order_from_completed(client, db):
    _set_account()
    body = _mcp_body(_product(client), "in", purchase_date="2099-06-01")
    assert _mcp_call(dict(body, dry_run=True), "in")["order_status"] == "suspended"
    result = _mcp_call(body, "in")
    assert result["order_status"] == "suspended"
    status = tools.get_recording_status({"intake_id": result["intake_id"]})
    assert status["status"] == "suspended"
    assert status["related_order_id"] == result["purchase_order_id"]


def test_assistant_rejects_unsupported_invoice_line_fields(client, db):
    _set_account()
    body = _mcp_body(_product(client), "out")
    body["items"][0]["original_invoice_item_id"] = 999999
    err = _mcp_error(body, "out")
    assert err.code == ErrorCode.INVOICE_FACE_INVALID and err.data["field"] == "items[0].original_invoice_item_id"
    assert db.query(Invoice).count() == 0


def test_missing_and_foreign_product_have_same_error_and_zero_writes(client, db):
    primary = get_account_id()
    other = client.post("/api/accounts", headers=make_headers(account_id=primary), json={
        "name": "合成外账商品", "code": f"PARITY-OTHER-{next(_SEQ)}",
        "type": "company", "taxpayer_type": TaxpayerType.SMALL_SCALE,
        "urban_tax_rate_tier": UrbanTaxRateTier.CITY,
    })
    assert other.status_code == 200, other.text
    other_id = other.json()["id"]
    foreign, _ = api_create_product(client, make_headers(account_id=other_id))
    assert db.query(models.Product).filter_by(id=foreign, account_id=other_id).one()
    _set_account()

    tracked = (Invoice, InvoiceIntake, models.InvoiceItem, AccountMove, AccountMoveLine,
               models.PurchaseOrder, models.PurchaseItem, models.SaleOrder, models.SaleItem,
               models.StockMove, models.Inventory, models.DocumentSequence)

    def facts():
        db.rollback()
        return {model.__tablename__: db.execute(model.__table__.select().order_by(model.id)).all()
                for model in tracked}

    for direction in ("in", "out"):
        for product_id in (foreign, 987654321):
            before = facts()
            http = client.post("/api/invoices/quick", json=_body(product_id, direction),
                               headers=make_headers(account_id=primary))
            assert http.status_code == 404, http.text
            assert _error(http)["code"] == ErrorCode.PRODUCT_NOT_FOUND.value, http.text
            assert facts() == before
            body = _mcp_body(product_id, direction)
            for preview in (True, False):
                error = _mcp_error(dict(body, dry_run=preview), direction)
                assert error.code is ErrorCode.PRODUCT_NOT_FOUND, error.code
                assert error.data["product_id"] == product_id
                assert facts() == before

"""An actual personal debt is never silently adjusted by independent returns."""
from decimal import Decimal
from uuid import uuid4

import pytest

import models
from finance_integration import get_existing_ledger_id
from models_finance import AccountMove, PurchaseReturn
from test_support.auth import test_auth_headers as authenticated_test_headers
from tests.integration.test_purchase_advance_reversal_source import _call, _history, _other_account
from tests.integration.test_purchase_invoice_linked_advance_result import _lines, _physical, _purchase, _snapshot

D = Decimal
CASES = ("company", "active", "missing", "reversed", "null_state", "foreign", "duplicate", "missing_person", "wrong_amount")


def prepare_return_case(client, db, case):
    """Create real originals; damage only an isolated copied historical sample."""
    h, _, order, product, original, advance = _purchase(client, db, "company" if case == "company" else "private_advance")
    aid, oid = order.account_id, order.id
    original_move_id = original.id
    advance_id = advance.id if advance is not None else None
    legacy = None
    detail = None
    if case == "missing":
        legacy = _history(db, (advance, None))
        assert db.get(models.PersonalAdvance, advance_id) is None
        detail = "原采购的个人垫付明细缺失或不唯一"
    elif case == "reversed":
        legacy = _history(db, (advance, {"is_reversed": True, "reversed_at": advance.advance_date_l1}))
        assert db.get(models.PersonalAdvance, advance_id).is_reversed is True
        detail = "原采购的个人垫付已冲红或实际状态待核"
    elif case == "null_state":
        legacy = _history(db, (advance, {"is_reversed": None}))
        assert db.get(models.PersonalAdvance, advance_id).is_reversed is None
        detail = "原采购的个人垫付已冲红或实际状态待核"
    elif case == "foreign":
        other = _other_account(client, aid)
        legacy = _history(db, (advance, {"account_id": other}))
        assert db.get(models.PersonalAdvance, advance_id).account_id == other
        detail = "原采购的个人垫付明细缺失或不唯一"
    elif case == "duplicate":
        _, _, other_order, _, _, second = _purchase(client, db, "private_advance")
        second_id = second.id
        assert other_order.id != oid and second_id != advance_id
        legacy = _history(db, (advance, {"is_reversed": True, "reversed_at": advance.advance_date_l1}),
                          (second, {"settled_entity_id": oid}))
        rows = db.query(models.PersonalAdvance).filter_by(account_id=aid, settled_entity_type="purchase_order",
                        settled_entity_id=oid).order_by(models.PersonalAdvance.id).all()
        assert [(row.id, row.is_reversed) for row in rows] == [(advance_id, True), (second_id, False)]
        detail = "原采购的个人垫付明细缺失或不唯一"
    elif case == "missing_person":
        legacy = _history(db, (advance, {"advancer_name": ""}))
        assert db.get(models.PersonalAdvance, advance_id).advancer_name == ""
        detail = "实际垫付人或发生日期缺失"
    elif case == "wrong_amount":
        legacy = _history(db, (advance, {"amount_l2": D("99.00")}))
        assert db.get(models.PersonalAdvance, advance_id).amount_l2 == D("99.00")
        detail = "派生垫付金额、形态或实际发生日期与原采购冲突"
    else:
        assert case in {"company", "active"}
        assert (advance is not None) == (case == "active")
    original = db.get(AccountMove, original_move_id)
    assert original.source_id == oid and original.is_reversal is False and original.state == "posted"
    assert _lines(db, original) == {"1405": D("100"), "2202" if case == "company" else "2241": D("-100")}
    stock = db.query(models.Inventory).filter_by(account_id=aid, product_id=product).one()
    assert (stock.quantity_l4, stock.total_value_l4) == (4, D("100"))
    payload = {"return_date": "2026-06-02", "items": [{"product_id": product, "quantity": 1}],
               "reason": "合成原采购独立退货", "idempotency_key": uuid4().hex}
    return h, aid, oid, product, advance_id, detail, legacy, payload


def select_actual_mcp(db, aid, monkeypatch):
    # A history copy gets its own actual test login, discovery and selected
    # permanent ledger identity. Never set or spoof the ledger scope directly.
    from mcp_server import account_context

    auth = authenticated_test_headers(db=db, account_id=aid)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", auth["Authorization"].split(" ", 1)[1])
    monkeypatch.delenv("MCP_ACCOUNT_ID", raising=False)
    account_context.init_default_account()
    context = _call("get_connection_context", {})
    book = next(row for row in context["accounts"] if row["id"] == aid)
    selected = _call("set_current_account", {"account_id": aid, "instance_id": context["identity"]["instance_id"],
                                              "ledger_uid": book["ledger_uid"]})
    assert selected["ok"]
    return account_context


def assert_return_refusal(error, case, oid, advance_id, detail):
    if case == "active":
        assert error["code"] == "VALIDATION_ERROR"
        assert error["data"] == {
            "details": "该采购已有个人垫付明细，独立退货不能同步准确冲减按人债务；请核对偿还后正式更正",
            "purchase_order_id": oid, "advance_id": advance_id,
        }
    else:
        assert error["code"] == "TRUTH_SOURCE_FIELD_MISSING"
        assert error["data"] == {"field": "purchase_order_advance", "field_label": "实际原采购及唯一有效个人垫付责任",
                                 "purchase_order_id": oid, "details": detail}
        assert "STOP_RETRYING" in error["ai_instruction"]
        # In particular a foreign row's ID/name is not disclosed by a failed
        # same-ledger operation; only the authorized original purchase is known.
        assert "advance_id" not in error["data"]


@pytest.mark.parametrize("case", CASES)
def test_independent_purchase_return_preserves_actual_named_debt(client, db, fresh_tables, monkeypatch, case):
    h, aid, oid, product, advance_id, detail, legacy, payload = prepare_return_case(client, db, case)
    context = select_actual_mcp(db, aid, monkeypatch)
    try:
        before = _snapshot(db)
        path = f"/api/purchases/{oid}/return"
        if case == "company":
            response = client.post(path, headers=h, json=payload)
            assert response.status_code == 200, response.text
            db.expire_all()
            ledger = get_existing_ledger_id(db, aid)
            doc = db.query(PurchaseReturn).filter_by(ledger_id=ledger, original_order_id=oid).one()
            assert doc.total_with_tax_l1 == D("25.00") and doc.status == "posted"
            assert _lines(db, db.get(AccountMove, doc.move_id)) == {"2202": D("25"), "1405": D("-25")}
            stock = db.query(models.Inventory).filter_by(account_id=aid, product_id=product).one()
            assert (stock.quantity_l4, stock.total_value_l4) == (3, D("75"))
            assert db.query(models.PersonalAdvance).filter_by(account_id=aid, settled_entity_type="purchase_order",
                                                               settled_entity_id=oid).count() == 0
            receipt = response.json()["data"]["return_receipt"]
            assert receipt["return_id"] == doc.id and receipt["move_id"] == doc.move_id
            after = _snapshot(db)
            replay = _call("return_purchase_order", {"order_id": oid, **payload})
            assert replay["ok"] and replay["idempotent_replay"]
            assert replay["return_receipt"]["return_id"] == doc.id
            assert _snapshot(db) == after and after != before
        else:
            # Both real dispatcher entry points must refuse this exact original
            # request, before a return, stock move, receivable or audit posts.
            refused = _call("return_purchase_order", {"order_id": oid, **payload})
            assert "error" in refused, refused
            assert_return_refusal(refused["error"], case, oid, advance_id, detail)
            assert _snapshot(db) == before
            response = client.post(path, headers=h, json=payload)
            assert response.status_code == 422, response.text
            assert_return_refusal(response.json()["error"], case, oid, advance_id, detail)
            assert _snapshot(db) == before
            stock = db.query(models.Inventory).filter_by(account_id=aid, product_id=product).one()
            assert (stock.quantity_l4, stock.total_value_l4) == (4, D("100"))
            assert not db.query(PurchaseReturn).filter_by(original_order_id=oid).all()
        if legacy is not None:
            assert _physical(legacy[0]) == legacy[1]
        else:
            assert case in {"company", "active"}
    finally:
        context.init_default_account()


@pytest.mark.parametrize("case", ["active", "missing"])
def test_private_return_rejected_before_even_requesting_confirmation(client, db, fresh_tables, monkeypatch, case):
    from commands import confirmation

    h, aid, oid, _, advance_id, detail, legacy, payload = prepare_return_case(client, db, case)
    context = select_actual_mcp(db, aid, monkeypatch)
    # Do not use the suite's approved-frontend fixture for this check. Neither
    # HTTP nor actual MCP is allowed to request a card for an unprovable action.
    token = confirmation._auto_confirm.set(False)
    try:
        before = _snapshot(db)
        response = client.post(f"/api/purchases/{oid}/return", headers=h, json=payload)
        assert response.status_code == 422, response.text
        assert_return_refusal(response.json()["error"], case, oid, advance_id, detail)
        assert _snapshot(db) == before
        refused = _call("return_purchase_order", {"order_id": oid, **payload})
        assert "error" in refused and "confirm_token" not in refused, refused
        assert_return_refusal(refused["error"], case, oid, advance_id, detail)
        assert _snapshot(db) == before
        if legacy is not None:
            assert _physical(legacy[0]) == legacy[1]
        else:
            assert case == "active"
    finally:
        confirmation._auto_confirm.reset(token)
        context.init_default_account()

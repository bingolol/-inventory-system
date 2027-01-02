"""Actual inventory stocktake must preserve the verified stock account, not default to 1405."""
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from factories import api_create_product, api_create_supplier
from helpers import get_account_id, get_entity_id, headers
from models import Inventory, PurchaseOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.general_ledger_identity import get_existing_ledger_id

D = Decimal


def _lines(db, move):
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == move.ledger_id).all()
    assert len(rows) == len(move.line_ids)
    return {account.code: line.debit_l2 - line.credit_l2 for line, account in rows}


def _net_stock_accounts(db, ledger_id):
    values = {"1403": D(0), "1405": D(0)}
    rows = db.query(AccountMoveLine, LedgerAccount.code).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).join(AccountMove, AccountMove.id == AccountMoveLine.move_id).filter(
        AccountMove.ledger_id == ledger_id, AccountMove.state == "posted",
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code.in_(tuple(values)),
    ).all()
    for line, code in rows:
        values[code] += line.debit_l2 - line.credit_l2
    return values


def _stock(client, db, purpose):
    account_id = get_account_id()
    product_id, _ = api_create_product(client, headers(), name=f"合成{purpose}盘点商品")
    supplier_id, _ = api_create_supplier(client, headers())
    result = client.post("/api/purchases/no-invoice", headers=headers(), json={
        "supplier_id": supplier_id, "business_date": "2026-06-05",
        "payment_method": "company", "payment_status": "unpaid", "purpose": purpose,
        "idempotency_key": uuid4().hex,
        "items": [{"product_id": product_id, "quantity": 2, "unit_price": "50.00"}],
    })
    assert result.status_code == 200, result.text
    purchase_id = result.json()["data"]["purchase_id"]
    db.expire_all()
    purchase = db.get(PurchaseOrder, purchase_id)
    code = "1403" if purpose == "materials" else "1405"
    assert purchase.account_id == account_id and purchase.inventory_account_code_l3 == code
    ledger_id = get_existing_ledger_id(db, account_id)
    assert ledger_id is not None
    move = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type="purchase_order",
        source_id=purchase_id, state="posted", is_reversal=False).one()
    assert _lines(db, move) == {code: D("100.00"), "2202": D("-100.00")}
    inv = db.query(Inventory).filter_by(account_id=account_id, product_id=product_id).one()
    assert (inv.quantity_l4, inv.total_value_l4) == (2, D("100.00"))
    return account_id, product_id, ledger_id, code, purchase, move


@pytest.mark.parametrize("purpose", ["materials", "resale"])
@pytest.mark.parametrize("target", [1, 3], ids=["loss", "gain"])
def test_real_stocktake_preserves_original_account(client, db, purpose, target):
    account_id, product_id, ledger_id, code, _purchase, _move = _stock(client, db, purpose)
    before = _net_stock_accounts(db, ledger_id)
    assert before[code] == D("100.00") and sum(before.values()) == D("100.00")
    payload = {"quantity": target, "adjust_date": "2026-06-06", "reason": "合成实际盘点",
        "idempotency_key": uuid4().hex, "approved": False, "gain_account_code": "6601"}
    if target > 2:
        payload["unit_cost"] = "50.00"
    result = client.put(f"/api/inventory/{product_id}", headers=headers(), json=payload)
    assert result.status_code == 200, result.text
    adj_id = result.json()["adjustment_id"]
    db.expire_all()
    stock = db.query(StockMove).filter_by(account_id=account_id, product_id=product_id,
        source_type="inventory_adjustment", source_id=adj_id).one()
    move = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type="inventory_adjustment",
        source_id=adj_id, state="posted", is_reversal=False).one()
    delta = D(target - 2) * 50
    assert stock.quantity_l1 == target - 2 and stock.total_cost_l2 == abs(delta)
    assert move.date_l1 == date(2026, 6, 6)
    inv = db.query(Inventory).filter_by(account_id=account_id, product_id=product_id).one()
    assert (inv.quantity_l4, inv.total_value_l4) == (target, D(target * 50))
    actual_lines = _lines(db, move)
    actual_balances = _net_stock_accounts(db, ledger_id)
    # Independent business and per-account GL proofs: a sum across both accounts is insufficient.
    expected = dict(before); expected[code] += delta
    assert (actual_lines, actual_balances) == ({code: delta, "1901": -delta}, expected)


def _adjust(client, product_id, *, target=3, day="2026-06-06", key=None, unit_cost="50.00"):
    body = {"quantity": target, "adjust_date": day, "reason": "合成实际盘点",
            "idempotency_key": key or uuid4().hex, "approved": False, "gain_account_code": "6601"}
    if unit_cost is not None:
        body["unit_cost"] = unit_cost
    return client.put(f"/api/inventory/{product_id}", headers=headers(), json=body)


def _assert_rejected_without_change(client, db, product_id, *, expected, **kwargs):
    from tests.integration.test_ledger_identity import _physical_snapshot

    # A historical copy receives a genuine new test login before taking the zero-write baseline.
    assert client.get("/api/accounts", headers=headers()).status_code == 200
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    result = _adjust(client, product_id, **kwargs)
    assert result.status_code == 422, result.text
    assert result.json()["error"]["code"] == expected, result.text
    db.rollback()
    after = _physical_snapshot(db.get_bind())
    assert after == before
    return result


def test_first_gain_without_classification_does_not_invent_goods(client, db):
    product, _ = api_create_product(client, headers(), name="首次未核实用途商品")
    rejected = _assert_rejected_without_change(client, db, product,
                                                expected="TRUTH_SOURCE_FIELD_MISSING")
    assert rejected.json()["error"]["code"] == "TRUTH_SOURCE_FIELD_MISSING"


@pytest.mark.parametrize("bad_source", ["mismatched_purchase_class", "foreign_purchase_id"])
def test_bad_original_purchase_evidence_is_not_classification(client, db, bad_source):
    from tests.integration.test_ledger_identity import _new, _scoped

    aid, product, ledger, _, purchase, move = _stock(client, db, "materials")
    stock = db.query(StockMove).filter_by(account_id=aid, product_id=product,
        source_id=purchase.id, source_type="purchase_order").one()
    if bad_source == "mismatched_purchase_class":
        db.load_history((purchase, {"inventory_account_code_l3": "1405"}))
        assert db.get(PurchaseOrder, purchase.id).inventory_account_code_l3 == "1405"
    else:
        foreign = _new(client, "stock-classification-foreign")
        partner = _scoped(client, "POST", "/api/suppliers", foreign,
            json={"name": "异账真实供应商", "confirm_duplicate_name": False})
        assert partner.status_code == 200, partner.text
        goods = _scoped(client, "POST", "/api/products", foreign,
            json={"name": "异账真实商品", "sku": "FOREIGN-STOCK", "unit": "个", "confirm_duplicate_name": False,
                  "category": "stock", "initial_stock": 0, "min_stock": 0, "purchase_price": "50", "sale_price": "50", "track_inventory": True})
        assert goods.status_code == 200, goods.text
        other_purchase = _scoped(client, "POST", "/api/purchases/no-invoice", foreign, json={
            "supplier_id": get_entity_id(partner.json()), "business_date": "2026-06-05",
            "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
            "idempotency_key": uuid4().hex,
            "items": [{"product_id": get_entity_id(goods.json()), "quantity": 2, "unit_price": "50.00"}],
        })
        assert other_purchase.status_code == 200, other_purchase.text
        foreign_id = other_purchase.json()["data"]["purchase_id"]
        assert foreign_id != purchase.id and db.get(PurchaseOrder, foreign_id).account_id == foreign["id"]
        db.load_history((stock, {"source_id": foreign_id}))
        assert db.get(StockMove, stock.id).source_id == foreign_id
    assert _lines(db, db.get(AccountMove, move.id)) == {"1403": D(100), "2202": D(-100)}
    assert _net_stock_accounts(db, ledger) == {"1403": D(100), "1405": D(0)}
    _assert_rejected_without_change(client, db, product, expected="TRUTH_SOURCE_FIELD_MISSING")


def test_stocktake_before_actual_purchase_still_refused(client, db):
    _, product, _, _, _, _ = _stock(client, db, "materials")
    rejected = _assert_rejected_without_change(client, db, product, day="2026-06-04",
                                                expected="INVENTORY_COST_BASIS_INVALID")
    assert rejected.json()["error"]["code"] == "INVENTORY_COST_BASIS_INVALID"


def test_verified_actual_opening_establishes_inventory_goods(client, db):
    from factories import api_create_opening_stock

    aid = get_account_id()
    product, _ = api_create_product(client, headers(), name="有真实期初的盘点商品")
    api_create_opening_stock(client, headers(), [(product, 2, "50")], date="2026-06-05")
    ledger = get_existing_ledger_id(db, aid)
    assert _net_stock_accounts(db, ledger) == {"1403": D(0), "1405": D(100)}
    result = _adjust(client, product)
    assert result.status_code == 200, result.text
    db.expire_all()
    assert _net_stock_accounts(db, ledger) == {"1403": D(0), "1405": D(150)}


def test_material_stocktake_replay_approval_and_reverse_preserve_original_class(client, db):
    from tests.integration.test_ledger_identity import _physical_snapshot

    aid, product, ledger, _, _, _ = _stock(client, db, "materials")
    key = uuid4().hex
    result = _adjust(client, product, target=1, key=key, unit_cost=None)
    assert result.status_code == 200, result.text
    data = result.json()
    adj_id = data["adjustment_id"]
    original = data["adjustment_receipt"]["original_receipt"]
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    replay = _adjust(client, product, target=1, key=key, unit_cost=None)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["adjustment_receipt"]["original_receipt"] == original
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

    approval = client.post(f"/api/inventory/{product}/approve", headers=headers(), json={
        "adj_id": adj_id, "disposition": "management", "approve_date": "2026-06-06",
        "gain_account_code": "6601",
    })
    assert approval.status_code == 200, approval.text
    db.expire_all()
    assert _lines(db, db.get(AccountMove, approval.json()["move_id"])) == {"6601": D(50), "1901": D(-50)}
    assert _net_stock_accounts(db, ledger) == {"1403": D(50), "1405": D(0)}

    reversed_result = client.post(f"/api/inventory/{product}/adjustments/{adj_id}/reverse", headers=headers(),
                                  json={"reason": "合成原次冲红"})
    assert reversed_result.status_code == 200, reversed_result.text
    assert reversed_result.json()["original_receipt"] == original
    db.expire_all()
    original_move = db.get(AccountMove, original["transition_voucher_id"])
    reversal = db.query(AccountMove).filter_by(ledger_id=ledger, reversed_entry_id=original_move.id,
                                                state="posted", is_reversal=True).one()
    assert _lines(db, reversal) == {"1403": D(50), "1901": D(-50)}
    assert _net_stock_accounts(db, ledger) == {"1403": D(100), "1405": D(0)}
    inv = db.query(Inventory).filter_by(account_id=aid, product_id=product).one()
    assert (inv.quantity_l4, inv.total_value_l4) == (2, D(100))


def test_wrong_but_balanced_actual_writer_account_is_rejected(client, db, monkeypatch):
    """Both account patterns may be valid in isolation; a wrong same-book class is not."""
    import finance_integration
    from tests.integration.test_ledger_identity import _physical_snapshot

    _, product, _, _, _, _ = _stock(client, db, "materials")
    actual_writer = finance_integration.post_journal
    reached = []

    def wrong_stock_code(db, account_id, kind, source):
        if kind == "inventory_loss":
            assert source["inventory_account_code"] == "1403"
            reached.append(source["inventory_account_code"])
            source = {**source, "inventory_account_code": "1405"}
        return actual_writer(db, account_id, kind, source)

    monkeypatch.setattr(finance_integration, "post_journal", wrong_stock_code)
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    result = _adjust(client, product, target=1, unit_cost=None)
    assert reached == ["1403"]
    assert result.status_code == 422, result.text
    assert result.json()["error"]["code"] == "TRUTH_SOURCE_FIELD_MISSING"
    assert result.json()["error"]["data"]["field"] == "inventory_account_code"
    assert result.json()["error"]["data"]["details"] == "实际盘点存货科目与盘点前可核实分类不一致"
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

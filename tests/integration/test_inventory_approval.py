"""#72 库存盘盈盘亏两阶段 — HTTP 集成验证"""
from datetime import datetime
from decimal import Decimal

from factories import api_create_product
from helpers import get_account_id, make_headers
from models import Inventory, StockMove
from models_finance import AccountMoveLine, Ledger, LedgerAccount


def _seed_stock(db, product_id, quantity=10, unit_cost=100):
    """为盘亏场景预置账面库存（StockMove + Inventory 缓存同源）。"""
    account_id = get_account_id()
    db.add(StockMove(
        account_id=account_id, product_id=product_id,
        quantity_l1=Decimal(str(quantity)),
        unit_cost_l2=Decimal(str(unit_cost)),
        total_cost_l2=Decimal(str(quantity * unit_cost)),
        source_type="inventory_adjustment", source_id=0,
        move_date_l1=datetime(2026, 1, 1),
    ))
    db.add(Inventory(
        account_id=account_id, product_id=product_id,
        quantity_l4=quantity, average_cost_l4=Decimal(str(unit_cost)),
        total_value_l4=Decimal(str(quantity * unit_cost)),
    ))
    db.commit()


def _net(db, code):
    # 结束读事务，确保看到 API 已提交的数据
    db.rollback()
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    rows = db.query(
        AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(
        LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code == code,
    ).all()
    debit = sum((Decimal(str(r[0] or 0)) for r in rows), Decimal("0"))
    credit = sum((Decimal(str(r[1] or 0)) for r in rows), Decimal("0"))
    return debit, credit


def test_loss_adjustment_bridges_1901_then_approval_clears_it(client, db):
    h = make_headers(operator="user", account_id=get_account_id())
    product, _ = api_create_product(client, h, name="虚构盘点商品")
    _seed_stock(db, product, quantity=10, unit_cost=100)

    adjusted = client.put(f"/api/inventory/{product}", json={
        "quantity": 9, "unit_cost": 100,
        "adjust_date": "2026-09-15", "reason": "盘亏",
    }, headers=h)
    assert adjusted.status_code == 200, adjusted.text
    adj_id = adjusted.json()["adjustment_id"]
    assert adj_id > 0

    assert _net(db, "1901") == (Decimal("100.00"), Decimal("0.00"))
    assert _net(db, "6601") == (Decimal("0"), Decimal("0"))

    approved = client.post(f"/api/inventory/{product}/approve", json={
        "adj_id": adj_id, "disposition": "management",
        "approve_date": "2026-09-30",
    }, headers=h)
    assert approved.status_code == 200, approved.text
    assert approved.json()["direction"] == "loss"
    assert _net(db, "1901") == (Decimal("100.00"), Decimal("100.00"))
    assert _net(db, "6601") == (Decimal("100.00"), Decimal("0.00"))

    again = client.post(f"/api/inventory/{product}/approve", json={
        "adj_id": adj_id, "disposition": "management",
        "approve_date": "2026-09-30",
    }, headers=h)
    assert again.status_code == 409, again.text
    assert again.json()["error"]["code"] == "INVENTORY_ADJUSTMENT_ALREADY_APPROVED"


def test_gain_adjustment_approval_credits_income_account(client, db):
    h = make_headers(operator="user", account_id=get_account_id())
    product, _ = api_create_product(client, h, name="虚构盘盈商品")

    adjusted = client.put(f"/api/inventory/{product}", json={
        "quantity": 2, "unit_cost": 100,
        "adjust_date": "2026-09-15", "reason": "盘盈",
    }, headers=h)
    assert adjusted.status_code == 200, adjusted.text
    adj_id = adjusted.json()["adjustment_id"]
    assert _net(db, "1901") == (Decimal("0.00"), Decimal("200.00"))

    approved = client.post(f"/api/inventory/{product}/approve", json={
        "adj_id": adj_id, "disposition": "gain", "approve_date": "2026-09-30",
    }, headers=h)
    assert approved.status_code == 200, approved.text
    assert approved.json()["direction"] == "gain"
    assert _net(db, "1901") == (Decimal("200.00"), Decimal("200.00"))
    assert _net(db, "6601") == (Decimal("0.00"), Decimal("200.00"))


def test_approved_flag_posts_single_step_with_bridge_cleared(client, db):
    h = make_headers(operator="user", account_id=get_account_id())
    product, _ = api_create_product(client, h, name="虚构一步审批商品")
    _seed_stock(db, product, quantity=10, unit_cost=100)

    adjusted = client.put(f"/api/inventory/{product}", json={
        "quantity": 9, "unit_cost": 100,
        "adjust_date": "2026-09-15", "reason": "盘亏", "approved": True,
    }, headers=h)
    assert adjusted.status_code == 200, adjusted.text

    assert _net(db, "1901") == (Decimal("100.00"), Decimal("100.00"))
    assert _net(db, "6601") == (Decimal("100.00"), Decimal("0.00"))

"""期初存货：总账与库存明细必须成对建立（方案 A 判据）。

背景：期初存货过去有两条各缺一半的路——
- `create_opening_balance(inventory_value=X)` 只写总账 1405，库存明细是空的，
  后续开单报“商品无库存记录”；
- `create_product(initial_stock=N)` 只写库存流水，不写凭证，1405 为 0。
两条都让「有账无货」或「有货无账」，差额解释不了。现在期初存货统一走
`create_opening_balance` 的 items：同一事务、同一 source_id，并与总额配对校验。
"""
from decimal import Decimal

import pytest

import models
from helpers import get_account_id, make_headers
from models_finance import AccountMoveLine, LedgerAccount


def _net(db, code):
    """当前账本某科目的（借方合计, 贷方合计）。"""
    from finance_integration import get_or_create_ledger_id

    db.rollback()
    ledger_id = get_or_create_ledger_id(db, get_account_id())
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == code).all()
    debit = sum((Decimal(str(r[0] or 0)) for r in rows), Decimal("0"))
    credit = sum((Decimal(str(r[1] or 0)) for r in rows), Decimal("0"))
    return debit, credit


def _product(client, headers, **overrides):
    payload = {
        "name": "虚构期初存货商品", "sku": "OPEN-SKU", "category": "商品",
        "unit": "件", "purchase_price": "30.00", "sale_price": "40.00",
        "min_stock": 0, "track_inventory": True, "initial_stock": 0,
    }
    payload.update(overrides)
    resp = client.post("/api/products", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"]


def _opening(client, headers, **overrides):
    payload = {
        "date": "2026-01-01",
        "cash_balance": "0", "bank_balance": "0", "accounts_receivable": "0",
        "inventory_value": "0", "fixed_assets_original": "0",
        "accumulated_depreciation": "0", "intangible_assets_original": "0",
        "accumulated_amortization": "0", "accounts_payable": "0",
        "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": "0", "retained_earnings": "0", "force": False,
    }
    payload.update(overrides)
    return client.post("/api/opening-balances", json=payload, headers=headers)


def test_期初存货明细与总账成对建立(client, db):
    h = make_headers(operator="user", account_id=get_account_id())
    product = _product(client, h)

    resp = _opening(client, h,
                    inventory_value="300",
                    paid_in_capital="300",
                    items=[{"product_id": product, "quantity": 10, "unit_cost": "30.00"}])
    assert resp.status_code == 200, resp.text

    # 三处必须相等：总账 1405 借方 = 明细金额合计 = 库存总额
    debit, credit = _net(db, "1405")
    assert debit == Decimal("300.00"), debit
    assert credit == Decimal("0.00"), credit

    db.rollback()
    inv = db.query(models.Inventory).filter(
        models.Inventory.account_id == get_account_id(),
        models.Inventory.product_id == product).one()
    assert inv.quantity_l4 == 10
    assert Decimal(str(inv.total_value_l4)) == Decimal("300.00")

    # 明细来自期初而非采购：来源类型是 product_opening，日期取期初日期
    move = db.query(models.StockMove).filter(
        models.StockMove.account_id == get_account_id(),
        models.StockMove.product_id == product).one()
    assert move.source_type == "product_opening"
    assert str(move.move_date_l1)[:10] == "2026-01-01"


def test_明细合计与总额不平则整笔拒绝(client, db):
    h = make_headers(operator="user", account_id=get_account_id())
    product = _product(client, h)

    resp = _opening(client, h,
                    inventory_value="299",
                    paid_in_capital="299",
                    items=[{"product_id": product, "quantity": 10, "unit_cost": "30.00"}])
    assert resp.status_code == 422, resp.text
    err = resp.json()["error"]
    assert err["code"] == "BALANCE_SHEET_UNBALANCED"
    # 差额必须报出来，不能只说“不平”。符号口径：明细合计 − 存货总额（正数=明细多了）
    assert err["data"]["difference"] == "1.00", err["data"]

    # 整笔不落库：没有期初、没有库存、没有凭证
    db.rollback()
    assert db.query(models.OpeningBalance).filter(
        models.OpeningBalance.account_id == get_account_id()).count() == 0
    assert db.query(models.Inventory).filter(
        models.Inventory.account_id == get_account_id(),
        models.Inventory.product_id == product).count() == 0
    assert _net(db, "1405") == (Decimal("0"), Decimal("0"))


def test_同一商品重复出现被拒(client, db):
    h = make_headers(operator="user", account_id=get_account_id())
    product = _product(client, h)
    resp = _opening(client, h,
                    inventory_value="600", paid_in_capital="600",
                    items=[{"product_id": product, "quantity": 10, "unit_cost": "30.00"},
                           {"product_id": product, "quantity": 10, "unit_cost": "30.00"}])
    assert resp.status_code == 422, resp.text
    assert "多次" in resp.text


def test_商品不存在被拒(client, db):
    h = make_headers(operator="user", account_id=get_account_id())
    resp = _opening(client, h,
                    inventory_value="30", paid_in_capital="30",
                    items=[{"product_id": 999999, "quantity": 1, "unit_cost": "30.00"}])
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"]["code"] == "PRODUCT_NOT_FOUND"


def test_不跟踪库存的商品不能进期初明细(client, db):
    h = make_headers(operator="user", account_id=get_account_id())
    service = _product(client, h, name="虚构服务类商品", sku="OPEN-SVC",
                       track_inventory=False, purchase_price="30.00")
    resp = _opening(client, h,
                    inventory_value="30", paid_in_capital="30",
                    items=[{"product_id": service, "quantity": 1, "unit_cost": "30.00"}])
    assert resp.status_code == 422, resp.text
    assert "不跟踪库存" in resp.text


def test_商品建档不再接受期初库存(client, db):
    """旧入口已废：它只写库存流水不写凭证，会让 1405 与库存脱节。"""
    h = make_headers(operator="user", account_id=get_account_id())
    resp = client.post("/api/products", json={
        "name": "虚构带期初库存商品", "sku": "OPEN-OLD", "category": "商品", "unit": "件",
        "purchase_price": "30.00", "sale_price": "40.00", "min_stock": 0,
        "track_inventory": True, "initial_stock": 5, "initial_stock_date": "2026-01-01",
    }, headers=h)
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "期初余额" in resp.text

    db.rollback()
    assert db.query(models.Product).filter(
        models.Product.account_id == get_account_id(),
        models.Product.sku == "OPEN-OLD").count() == 0, "拒绝时不得留下半成品商品"


def test_期初明细零成本被拒(client, db):
    """0 成本期初会让这批库存没有成本基础（P-6 口径随期初入口一起迁过来）。

    一行有成本、一行 0 成本：明细合计仍等于存货总额，配对校验过得去，
    这样才测得到零成本这道独立的守卫。
    """
    h = make_headers(operator="user", account_id=get_account_id())
    costed = _product(client, h, sku="OPEN-COST-OK")
    free = _product(client, h, name="虚构零成本商品", sku="OPEN-COST-ZERO")
    resp = _opening(client, h,
                    inventory_value="300", paid_in_capital="300",
                    items=[{"product_id": costed, "quantity": 10, "unit_cost": "30.00"},
                           {"product_id": free, "quantity": 5, "unit_cost": "0"}])
    assert resp.status_code == 422, resp.text
    err = resp.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert "成本" in str(err["data"]["details"])

    db.rollback()
    assert db.query(models.Inventory).filter(
        models.Inventory.account_id == get_account_id()).count() == 0, "整笔不落库"


def test_不带明细仍可只记总额(client, db):
    """向后兼容：只有总额没有明细的期初仍允许（例如明细已由采购单建立）。"""
    h = make_headers(operator="user", account_id=get_account_id())
    resp = _opening(client, h, inventory_value="120", paid_in_capital="120")
    assert resp.status_code == 200, resp.text
    assert _net(db, "1405")[0] == Decimal("120.00")

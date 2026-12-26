"""#467 期初重建：停用不安全的自动替换，旧期初未影响业务时冲红重建且只生效一次。

覆盖：
1. 1 月期初（银行 100/存货 300）→ 7 月重建（银行 200/存货 600）：不再叠加成 300/900/1200，
   总账、逐户银行、逐商品库存都对上；旧期初记录保留为历史并留下更正审计；
2. 跨日期重建（含把新期初建在更早日期）与同日期替换都只生效一次、核对三项；
3. 旧期初已影响后续出库/业务凭证/已结月份时拒绝自动替换并带出影响范围，
   库存、资金、凭证一律不变（force=True 也不能绕过）；
4. 重建前核对不一致（银行缓存对不上总账、旧期初存货总额没有逐商品明细）时拒绝，
   库存、资金、凭证不变。
"""
from datetime import date
from decimal import Decimal

import pytest

import models
from factories import (
    api_create_bank_account, api_create_product,
)
from helpers import make_headers
from models import OpeningBalance
from models_finance import AccountMove, AccountMoveLine, AccountPeriod, LedgerAccount

pytestmark = pytest.mark.integration

HEADERS = make_headers(operator="user", account_id=1)
SHADOW_CODE = "OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED"
BLOCKED_CODE = "OPENING_BALANCE_REBUILD_BLOCKED"
CHECK_FAILED_CODE = "OPENING_BALANCE_REBUILD_CHECK_FAILED"


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _opening_payload(opening_date, *, bank="0", inventory="0", paid="0", items=None, force=False):
    payload = {
        "date": opening_date,
        "cash_balance": "0",
        "bank_balance": bank,
        "accounts_receivable": "0",
        "inventory_value": inventory,
        "fixed_assets_original": "0",
        "accumulated_depreciation": "0",
        "intangible_assets_original": "0",
        "accumulated_amortization": "0",
        "accounts_payable": "0",
        "tax_payable": "0",
        "long_term_borrowings": "0",
        "paid_in_capital": paid,
        "retained_earnings": "0",
        "force": bool(force),
    }
    if items is not None:
        payload["items"] = items
    return payload


def _post_opening(client, payload):
    return client.post("/api/opening-balances", json=payload, headers=HEADERS)


def _error_of(response):
    assert response.status_code == 409, response.text
    return response.json()["error"]


def _ledger_net(db, code):
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.state == "posted",
        LedgerAccount.code == code,
    ).all()
    total = sum((Decimal(str(debit)) - Decimal(str(credit)) for debit, credit in rows),
                Decimal("0.00"))
    return total.quantize(Decimal("0.01"))


def _inventory_row(db, product_id):
    return db.query(models.Inventory).filter(
        models.Inventory.account_id == 1,
        models.Inventory.product_id == product_id,
    ).one()


def _bank_row(db, bank_id):
    return db.query(models.BankAccount).filter(models.BankAccount.id == bank_id).one()


def _opening_moves(db):
    return db.query(AccountMove).filter(
        AccountMove.source_type == "opening_balance",
    ).order_by(AccountMove.id.asc()).all()


def _stock_moves(db):
    return db.query(models.StockMove).filter(
        models.StockMove.account_id == 1,
    ).order_by(models.StockMove.id.asc()).all()


def _setup_product_and_bank(client, tag="467"):
    bank_id, _ = api_create_bank_account(client, HEADERS)
    product_id, _ = api_create_product(
        client, HEADERS, name=f"期初重建商品-{tag}", sku=f"SKU-467-{tag}",
        purchase_price="30.00", sale_price="50.00", track_inventory=True, min_stock=0,
    )
    return bank_id, product_id


def _seed_january_opening(client, bank_id, product_id, *, bank="100.00", inventory="300.00",
                          paid="400.00"):
    response = _post_opening(client, _opening_payload(
        "2026-01-01", bank=bank, inventory=inventory, paid=paid,
        items=[{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}],
    ))
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]


def _july_payload(product_id, *, force=False):
    return _opening_payload(
        "2026-07-01", bank="200.00", inventory="600.00", paid="800.00",
        items=[{"product_id": product_id, "quantity": 20, "unit_cost": "30.00"}],
        force=force,
    )


def test_rebuild_jan_to_jul_replaces_old_opening_once(client, db):
    bank_id, product_id = _setup_product_and_bank(client, "jan-jul")
    old_id = _seed_january_opening(client, bank_id, product_id)

    # 未确认前先返回确认门，不落库
    error = _error_of(_post_opening(client, _july_payload(product_id)))
    assert error["code"] == SHADOW_CODE
    assert error["data"]["previous_id"] == old_id
    assert error["data"]["previous_date"] == "2026-01-01"
    assert len(client.get("/api/opening-balances", headers=HEADERS).json()) == 1

    # 确认后：冲红旧期初并按新数字重建，只生效一次
    accepted = _post_opening(client, _july_payload(product_id, force=True))
    assert accepted.status_code == 200, accepted.text
    new_id = accepted.json()["data"]["id"]
    assert new_id != old_id

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1, "新期初只生效一次，不能与旧期初并存"
    assert active[0]["date"] == "2026-07-01"
    assert Decimal(active[0]["bank_balance"]) == Decimal("200.00")
    assert Decimal(active[0]["inventory_value"]) == Decimal("600.00")

    old = db.get(OpeningBalance, old_id)
    assert old is not None and old.is_reversed is True, "旧期初记录保留为历史"

    # 逐户银行 / 逐商品库存
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("200.00")
    inv = _inventory_row(db, product_id)
    assert Decimal(str(inv.quantity_l4)) == Decimal("20")
    assert Decimal(str(inv.total_value_l4)) == Decimal("600.00")

    # 总账：旧期初原凭证 + 冲红凭证 + 新期初凭证各一张，净额只等于新期初
    moves = _opening_moves(db)
    assert len(moves) == 3
    originals = [m for m in moves if not m.is_reversal]
    reversals = [m for m in moves if m.is_reversal]
    assert len(originals) == 2 and len(reversals) == 1
    old_original = next(m for m in originals if m.source_id == old_id)
    new_original = next(m for m in originals if m.source_id == new_id)
    reversal = reversals[0]
    assert reversal.source_id == old_id
    assert reversal.reversed_entry_id == old_original.id
    assert reversal.date_l1 == date(2026, 1, 1)
    assert new_original.date_l1 == date(2026, 7, 1)
    assert _ledger_net(db, "1002") == Decimal("200.00")
    assert _ledger_net(db, "1405") == Decimal("600.00")
    assert _ledger_net(db, "3001") == Decimal("-800.00")

    # 逐商品库存流水：原入库 + 冲红 + 新入库
    stock_moves = _stock_moves(db)
    assert len(stock_moves) == 3
    stock_reversal = next(m for m in stock_moves if m.source_type == "product_opening_reversal")
    assert stock_reversal.source_id == old_id
    assert Decimal(str(stock_reversal.quantity_l1)) == Decimal("-10")
    assert Decimal(str(stock_reversal.total_cost_l2)) == Decimal("300.00")

    # 报表：不再是 300/900/1200，而是 200/600/800
    bs = client.get("/api/financial-reports/balance-sheet",
                    params={"date": "2026-07-01"}, headers=HEADERS)
    assert bs.status_code == 200, bs.text
    body = bs.json()
    assert Decimal(str(body["monetary_funds"])) == Decimal("200.00")
    assert Decimal(str(body["inventory"])) == Decimal("600.00")
    assert Decimal(str(body["total_assets"])) == Decimal("800.00")
    assert Decimal(str(body["total_equity"])) == Decimal("800.00")

    # 更正审计：新期初创建日志 + 旧期初冲红日志
    logs = db.query(models.OperationLog).filter(
        models.OperationLog.account_id == 1,
        models.OperationLog.entity_type == "opening_balance",
    ).order_by(models.OperationLog.id.asc()).all()
    reverse_logs = [log for log in logs if log.operation == "reverse" and log.entity_id == old_id]
    assert len(reverse_logs) == 1
    assert "冲红旧期初" in reverse_logs[0].detail
    create_log = next(log for log in logs
                      if log.operation == "create" and log.entity_id == new_id)
    assert "冲红旧期初" in create_log.detail
    assert "核对总账、逐户银行、逐商品库存通过" in create_log.detail
    assert create_log.operator


def test_rebuild_to_earlier_date_replaces_old_opening_once(client, db):
    """跨日期重建也包含把新期初建在旧期初之前：同样冲红旧期初，只生效一次。"""
    bank_id, product_id = _setup_product_and_bank(client, "jul-jan")
    july = _post_opening(client, _opening_payload(
        "2026-07-01", bank="200.00", inventory="600.00", paid="800.00",
        items=[{"product_id": product_id, "quantity": 20, "unit_cost": "30.00"}],
    ))
    assert july.status_code == 200, july.text
    old_id = july.json()["data"]["id"]

    january_payload = _opening_payload(
        "2026-01-01", bank="100.00", inventory="300.00", paid="400.00",
        items=[{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}],
        force=True,
    )
    accepted = _post_opening(client, january_payload)
    assert accepted.status_code == 200, accepted.text
    new_id = accepted.json()["data"]["id"]

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["date"] == "2026-01-01"
    assert db.get(OpeningBalance, old_id).is_reversed is True
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("100.00")
    inv = _inventory_row(db, product_id)
    assert Decimal(str(inv.quantity_l4)) == Decimal("10")
    assert Decimal(str(inv.total_value_l4)) == Decimal("300.00")
    assert _ledger_net(db, "1002") == Decimal("100.00")
    assert _ledger_net(db, "1405") == Decimal("300.00")
    assert _ledger_net(db, "3001") == Decimal("-400.00")

    bs = client.get("/api/financial-reports/balance-sheet",
                    params={"date": "2026-07-01"}, headers=HEADERS).json()
    assert Decimal(str(bs["monetary_funds"])) == Decimal("100.00")
    assert Decimal(str(bs["inventory"])) == Decimal("300.00")
    assert Decimal(str(bs["total_assets"])) == Decimal("400.00")
    assert len([m for m in _opening_moves(db) if m.source_id == new_id and not m.is_reversal]) == 1


def test_same_date_repeat_submission_replaces_once_without_double_counting(client, db):
    """同日期再提交按替换口径：未确认先拦，确认后冲红旧记录、新期初同日生效，账只计一次。"""
    bank_id, product_id = _setup_product_and_bank(client, "repeat")
    old_id = _seed_january_opening(client, bank_id, product_id)
    accepted = _post_opening(client, _july_payload(product_id, force=True))
    assert accepted.status_code == 200, accepted.text
    july_id = accepted.json()["data"]["id"]

    snapshot = {
        "active": [row["id"] for row in client.get("/api/opening-balances", headers=HEADERS).json()],
        "opening_moves": len(_opening_moves(db)),
        "stock_moves": len(_stock_moves(db)),
        "logs": db.query(models.OperationLog).count(),
        "bank": Decimal(str(_bank_row(db, bank_id).balance_l4)),
        "qty": Decimal(str(_inventory_row(db, product_id).quantity_l4)),
        "value": Decimal(str(_inventory_row(db, product_id).total_value_l4)),
        "net_1002": _ledger_net(db, "1002"),
        "net_1405": _ledger_net(db, "1405"),
    }

    # 未确认：同日再提交返回确认门，状态一字不改
    error = _error_of(_post_opening(client, _july_payload(product_id, force=False)))
    assert error["code"] == SHADOW_CODE
    assert error["data"]["previous_id"] == july_id
    assert error["data"]["previous_date"] == "2026-07-01"
    assert [row["id"] for row in client.get("/api/opening-balances", headers=HEADERS).json()] == snapshot["active"]
    assert len(_opening_moves(db)) == snapshot["opening_moves"]
    assert len(_stock_moves(db)) == snapshot["stock_moves"]
    assert db.query(models.OperationLog).count() == snapshot["logs"]
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == snapshot["bank"]
    assert Decimal(str(_inventory_row(db, product_id).quantity_l4)) == snapshot["qty"]
    assert Decimal(str(_inventory_row(db, product_id).total_value_l4)) == snapshot["value"]
    assert _ledger_net(db, "1002") == snapshot["net_1002"]
    assert _ledger_net(db, "1405") == snapshot["net_1405"]
    assert db.get(OpeningBalance, old_id).is_reversed is True

    # 确认后：冲红 7 月旧记录，新期初仍落在 7 月 1 日；金额只计一次
    replaced = _post_opening(client, _july_payload(product_id, force=True))
    assert replaced.status_code == 200, replaced.text
    new_id = replaced.json()["data"]["id"]
    assert new_id != july_id

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == new_id and active[0]["date"] == "2026-07-01"
    db.expire_all()
    assert db.get(OpeningBalance, july_id).is_reversed is True
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("200.00")
    assert Decimal(str(_inventory_row(db, product_id).quantity_l4)) == Decimal("20")
    assert Decimal(str(_inventory_row(db, product_id).total_value_l4)) == Decimal("600.00")
    assert _ledger_net(db, "1002") == Decimal("200.00")
    assert _ledger_net(db, "1405") == Decimal("600.00")

    bs = client.get("/api/financial-reports/balance-sheet",
                    params={"date": "2026-07-01"}, headers=HEADERS)
    assert bs.status_code == 200, bs.text
    body = bs.json()
    assert Decimal(str(body["monetary_funds"])) == Decimal("200.00")
    assert Decimal(str(body["inventory"])) == Decimal("600.00")
    assert Decimal(str(body["total_assets"])) == Decimal("800.00")


def test_rebuild_blocked_when_old_opening_has_downstream_sale(client, db):
    bank_id, product_id = _setup_product_and_bank(client, "blocked-sale")
    old_id = _seed_january_opening(client, bank_id, product_id)

    sale = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": "INV-467-OUT-001",
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": "100.00",
        "tax_rate": "0",
        "tax_amount": "0",
        "counterparty_name": "期初重建测试客户",
        "seller_name": "本公司",
        "buyer_name": "期初重建测试客户",
        "issue_date": "2026-02-10",
        "business_date": "2026-02-10",
        "sale_order_action": "auto_create",
        "items": [{
            "product_id": product_id, "quantity": 2,
            "unit_price": "50.00", "tax_rate": "0",
        }],
    }, headers=HEADERS)
    assert sale.status_code in (200, 201), sale.text

    snapshot = {
        "active": [row["id"] for row in client.get("/api/opening-balances", headers=HEADERS).json()],
        "opening_moves": len(_opening_moves(db)),
        "stock_moves": len(_stock_moves(db)),
        "ledger_moves": db.query(AccountMove).count(),
        "bank": Decimal(str(_bank_row(db, bank_id).balance_l4)),
        "qty": Decimal(str(_inventory_row(db, product_id).quantity_l4)),
        "value": Decimal(str(_inventory_row(db, product_id).total_value_l4)),
    }
    assert snapshot["qty"] == Decimal("8")
    assert snapshot["value"] == Decimal("240.00")

    for force in (False, True):
        error = _error_of(_post_opening(client, _july_payload(product_id, force=force)))
        assert error["code"] == BLOCKED_CODE, "旧期初已影响后续业务，必须直接拒绝而不是弹确认"
        assert error["action"] == "none"
        assert error["data"]["previous_id"] == old_id
        assert error["data"]["previous_date"] == "2026-01-01"
        assert error["data"]["outbound_stock_moves"] >= 1
        assert error["data"]["business_moves"] >= 1
        assert "后续出库" in error["message"]
        assert "已过账业务凭证" in error["message"]
        assert "本次未改动库存、资金和凭证" in error["message"]

    assert [row["id"] for row in client.get("/api/opening-balances", headers=HEADERS).json()] == snapshot["active"]
    assert len(_opening_moves(db)) == snapshot["opening_moves"]
    assert len(_stock_moves(db)) == snapshot["stock_moves"]
    assert db.query(AccountMove).count() == snapshot["ledger_moves"]
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == snapshot["bank"]
    assert Decimal(str(_inventory_row(db, product_id).quantity_l4)) == snapshot["qty"]
    assert Decimal(str(_inventory_row(db, product_id).total_value_l4)) == snapshot["value"]
    assert db.get(OpeningBalance, old_id).is_reversed is False


def test_rebuild_blocked_when_period_closed_after_old_opening(client, db):
    bank_id, _ = _setup_product_and_bank(client, "closed-period")
    old_id = _post_opening(client, _opening_payload(
        "2026-01-01", bank="100.00", paid="100.00",
    )).json()["data"]["id"]
    from finance_integration import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, 1)
    db.add(AccountPeriod(
        ledger_id=ledger_id, name="2026-01",
        date_start=date(2026, 1, 1), date_end=date(2026, 1, 31),
        state="closed", cost_closed=True, profit_closed=True,
    ))
    db.commit()

    error = _error_of(_post_opening(client, _opening_payload(
        "2026-07-01", bank="200.00", paid="200.00", force=True,
    )))
    assert error["code"] == BLOCKED_CODE
    assert error["data"]["closed_periods"] == ["2026-01"]
    assert "已月结期间 2026-01" in error["message"]

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == old_id
    assert len(_opening_moves(db)) == 1
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("100.00")
    assert db.get(OpeningBalance, old_id).is_reversed is False


def test_rebuild_check_failed_when_bank_cache_mismatch(client, db):
    bank_id, product_id = _setup_product_and_bank(client, "bank-mismatch")
    old_id = _seed_january_opening(client, bank_id, product_id)
    bank_row = _bank_row(db, bank_id)
    bank_row.balance_l4 = Decimal("50.00")
    db.commit()

    error = _error_of(_post_opening(client, _july_payload(product_id, force=True)))
    assert error["code"] == CHECK_FAILED_CODE
    assert "逐户银行核对不一致" in error["message"]
    assert "本次未改动库存、资金和凭证" in error["message"]
    assert any(item["kind"] == "bank" for item in error["data"]["mismatches"])

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == old_id
    assert len(_opening_moves(db)) == 1
    assert len(_stock_moves(db)) == 1
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("50.00")
    inv = _inventory_row(db, product_id)
    assert Decimal(str(inv.quantity_l4)) == Decimal("10")
    assert Decimal(str(inv.total_value_l4)) == Decimal("300.00")
    assert _ledger_net(db, "1002") == Decimal("100.00")
    assert db.get(OpeningBalance, old_id).is_reversed is False


def test_rebuild_check_failed_when_old_inventory_has_no_item_detail(client, db):
    bank_id, product_id = _setup_product_and_bank(client, "legacy-total-only")
    created = _post_opening(client, _opening_payload(
        "2026-01-01", bank="100.00", inventory="300.00", paid="400.00",
    ))
    assert created.status_code == 200, created.text
    old_id = created.json()["data"]["id"]

    error = _error_of(_post_opening(client, _july_payload(product_id, force=True)))
    assert error["code"] == CHECK_FAILED_CODE
    assert "没有逐商品库存流水" in error["message"]
    assert any(item["kind"] == "inventory" for item in error["data"]["mismatches"])

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == old_id
    assert len(_opening_moves(db)) == 1
    assert _stock_moves(db) == []
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("100.00")
    assert _ledger_net(db, "1405") == Decimal("300.00")
    assert db.get(OpeningBalance, old_id).is_reversed is False


def test_rebuild_rolls_back_when_stock_reversal_fails_midway(client, db):
    """重建中途失败（第二个商品库存不足）必须整体回滚：第一个商品也不能被冲红。"""
    bank_id, _ = api_create_bank_account(client, HEADERS)
    p1, _ = api_create_product(
        client, HEADERS, name="期初重建商品-回滚1", sku="SKU-467-RB1",
        purchase_price="30.00", sale_price="50.00", track_inventory=True, min_stock=0,
    )
    p2, _ = api_create_product(
        client, HEADERS, name="期初重建商品-回滚2", sku="SKU-467-RB2",
        purchase_price="30.00", sale_price="50.00", track_inventory=True, min_stock=0,
    )
    created = _post_opening(client, _opening_payload(
        "2026-01-01", bank="100.00", inventory="600.00", paid="700.00",
        items=[
            {"product_id": p1, "quantity": 10, "unit_cost": "30.00"},
            {"product_id": p2, "quantity": 10, "unit_cost": "30.00"},
        ],
    ))
    assert created.status_code == 200, created.text
    old_id = created.json()["data"]["id"]

    inv2 = _inventory_row(db, p2)
    inv2.quantity_l4 = 5
    db.commit()
    db.expire_all()

    response = _post_opening(client, _opening_payload(
        "2026-07-01", bank="200.00", inventory="600.00", paid="800.00",
        items=[{"product_id": p1, "quantity": 20, "unit_cost": "30.00"}],
        force=True,
    ))
    error = _error_of(response)
    assert error["code"] == "INVENTORY_INSUFFICIENT"

    db.expire_all()
    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == old_id
    assert len(_opening_moves(db)) == 1, "旧期初凭证的冲红也必须回滚"
    assert len(_stock_moves(db)) == 2, "第一个商品的冲红流水也必须回滚"
    assert db.get(OpeningBalance, old_id).is_reversed is False
    inv1 = _inventory_row(db, p1)
    assert Decimal(str(inv1.quantity_l4)) == Decimal("10")
    assert Decimal(str(inv1.total_value_l4)) == Decimal("300.00")
    assert Decimal(str(_inventory_row(db, p2).quantity_l4)) == Decimal("5")
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("100.00")
    assert _ledger_net(db, "1002") == Decimal("100.00")
    assert _ledger_net(db, "1405") == Decimal("600.00")

"""#467 期初重建：停用不安全的自动替换，旧期初未影响业务时冲红重建且只生效一次。

覆盖：
1. 1 月期初（银行 100/存货 300）→ 7 月重建（银行 200/存货 600）：不再叠加成 300/900/1200，
   总账、逐户银行、逐商品库存都对上；旧期初记录保留为历史并留下更正审计；
2. 跨日期重建（含把新期初建在更早日期）与同日期异事实替换都只生效一次、核对三项；
   同日期同完整事实原次重放返回原期初及原券，force 也不得再次冲红和入账；
3. 旧期初已影响后续出库/业务凭证/已结月份时拒绝自动替换并带出影响范围，
   库存、资金、凭证一律不变（force=True 也不能绕过）；
4. 重建前核对不一致（银行缓存对不上总账、旧期初存货总额没有逐商品明细）时拒绝，
   库存、资金、凭证不变。
"""
from datetime import date
from decimal import Decimal
from tests.integration.test_opening_correction_478 import reviewed_opening_payload

import pytest

import models
from factories import (
    api_create_bank_account, api_create_product, api_create_customer,
)
from helpers import make_headers
from models import OpeningBalance
from models_finance import AccountMove, AccountMoveLine, AccountPeriod, LedgerAccount, LedgerAccountBalance
from tests.integration.test_month_end_shared_check_485 import _post_close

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
    accepted = _post_opening(client, reviewed_opening_payload(client, _july_payload(product_id, force=True), headers=HEADERS))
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
    accepted = _post_opening(client, reviewed_opening_payload(client, january_payload, headers=HEADERS))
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


def _opening_state(db):
    db.expire_all()
    return tuple(tuple(db.execute(model.__table__.select().order_by(*model.__table__.primary_key.columns)).all())
                 for model in (OpeningBalance, models.OpeningBalanceBankAllocation, models.BankAccount,
                               models.StockMove, models.Inventory, AccountMove, AccountMoveLine,
                               LedgerAccountBalance, AccountPeriod, models.OperationLog))


def test_same_date_repeat_submission_replaces_once_without_double_counting(client, db):
    """同日同事实只回原记录；同日异事实必须确认后正式冲红、正确数据只生效一次。"""
    bank_id, product_id = _setup_product_and_bank(client, "repeat")
    old_id = _seed_january_opening(client, bank_id, product_id)
    # 与最后目标明确区分：实际用户核对发现7月期初180/540需更正为200/600。
    previous = _opening_payload(
        "2026-07-01", bank="180.00", inventory="540.00", paid="720.00",
        items=[{"product_id": product_id, "quantity": 18, "unit_cost": "30.00"}], force=True,
    )
    previous = reviewed_opening_payload(client, previous, headers=HEADERS)
    accepted = _post_opening(client, previous)
    assert accepted.status_code == 200, accepted.text
    july_id = accepted.json()["data"]["id"]
    july_move = accepted.json()["data"]["journal_move_id"]
    assert july_id != old_id and july_move is not None
    snapshot = _opening_state(db)
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("180.00")
    assert Decimal(str(_inventory_row(db, product_id).quantity_l4)) == Decimal("18")
    assert Decimal(str(_inventory_row(db, product_id).total_value_l4)) == Decimal("540.00")
    assert _ledger_net(db, "1002") == Decimal("180.00")
    assert _ledger_net(db, "1405") == Decimal("540.00")
    assert _ledger_net(db, "3001") == Decimal("-720.00")

    # 完整原事实重送是原次幂等（不因force=true或原响应丢失而反向重建）。
    for force in (False, True):
        replay = _post_opening(client, {**previous, "force": force})
        assert replay.status_code == 200, replay.text
        assert replay.json()["data"]["id"] == july_id
        assert replay.json()["data"]["journal_move_id"] == july_move
        assert _opening_state(db) == snapshot

    # 同日不同事实不得套原幂等；未确认先显示原记录且一字不改。
    error = _error_of(_post_opening(client, _july_payload(product_id, force=False)))
    assert error["code"] == SHADOW_CODE
    assert error["data"]["previous_id"] == july_id
    assert error["data"]["previous_date"] == "2026-07-01"
    assert _opening_state(db) == snapshot
    assert db.get(OpeningBalance, old_id).is_reversed is True

    # 确认后：冲红7月旧记录，新期初仍在7月1日；原验收200/600/800不改变。
    replaced = _post_opening(client, reviewed_opening_payload(client, _july_payload(product_id, force=True), headers=HEADERS))
    assert replaced.status_code == 200, replaced.text
    new_id = replaced.json()["data"]["id"]
    new_move = replaced.json()["data"]["journal_move_id"]
    assert new_id != july_id and new_move != july_move

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == new_id and active[0]["date"] == "2026-07-01"
    db.expire_all()
    assert db.get(OpeningBalance, july_id).is_reversed is True
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("200.00")
    assert Decimal(str(_inventory_row(db, product_id).quantity_l4)) == Decimal("20")
    assert Decimal(str(_inventory_row(db, product_id).total_value_l4)) == Decimal("600.00")
    assert _ledger_net(db, "1002") == Decimal("200.00")
    assert _ledger_net(db, "1405") == Decimal("600.00")
    assert _ledger_net(db, "3001") == Decimal("-800.00")
    moves = _opening_moves(db)
    assert len(moves) == 5 and len([m for m in moves if m.is_reversal]) == 2
    assert [m.reversed_entry_id for m in moves if m.is_reversal and m.source_id == july_id] == [july_move]
    assert db.get(AccountMove, july_move).date_l1 == db.get(AccountMove, new_move).date_l1 == date(2026, 7, 1)
    assert len(_stock_moves(db)) == 5
    final_state = _opening_state(db)
    for force in (False, True):
        replay = _post_opening(client, _july_payload(product_id, force=force))
        assert replay.status_code == 200, replay.text
        assert replay.json()["data"]["id"] == new_id and replay.json()["data"]["journal_move_id"] == new_move
        assert _opening_state(db) == final_state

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

    customer_id, _ = api_create_customer(client, HEADERS, name="期初重建测试客户")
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
        "sale_order_action": "auto_create", "partner_id": customer_id,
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
    original = _post_opening(client, _opening_payload("2026-01-01", bank="100.00", paid="100.00"))
    assert original.status_code == 200, original.text
    old_id = original.json()["data"]["id"]
    old_move = original.json()["data"]["journal_move_id"]
    from finance_integration import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, 1)
    # 真实正式月结，不由测试直接塞一个关闭状态绕过共同核对。
    db.rollback()
    closed = _post_close(client, period="2026-01")
    assert closed.status_code == 200 and closed.json()["status"] == "ok", closed.text
    db.expire_all()
    period = db.query(AccountPeriod).filter_by(ledger_id=ledger_id, name="2026-01").one()
    assert period.state == "closed" and period.profit_closed
    from services.accounting_periods import is_period_closed
    # 本场景只有期初银行，无成本结转；正式月结仍关闭整个1月。
    assert is_period_closed(db, 1, date(2026, 1, 1))
    assert not is_period_closed(db, 1, date(2026, 7, 1))
    assert db.get(AccountMove, old_move).date_l1 == date(2026, 1, 1)
    before = _opening_state(db)
    # 新7月未关闭，命中的是旧原始事实日期的统一前置期间闸，不是新日期。
    for force in (False, True):
        error = _error_of(_post_opening(client, _opening_payload(
            "2026-07-01", bank="200.00", paid="200.00", force=force,
        )))
        assert error["code"] == "PERIOD_CLOSED"
        assert error["data"]["period"] == "2026-01"
        assert error["data"]["command"] == "CreateOpeningBalance"
        assert "2026-01" in error["message"] and "已月结" in error["message"]
        assert _opening_state(db) == before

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
    """第二商品缓存缺损：实际原流与成本真源拒绝，整个重建不产生任何业务记录。"""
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

    target = reviewed_opening_payload(client, _opening_payload(
        "2026-07-01", bank="200.00", inventory="600.00", paid="800.00",
        items=[{"product_id": p1, "quantity": 20, "unit_cost": "30.00"}],
        force=True,
    ), headers=HEADERS)
    inv2 = _inventory_row(db, p2)
    inv2.quantity_l4 = 5
    db.commit()
    db.expire_all()

    from tests.integration.test_ledger_identity import _physical_snapshot
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
    response = _post_opening(client, target)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVENTORY_COST_BASIS_INVALID"
    assert error["data"]["details"] == f"商品 #{p2} 原库存流水与实际缓存数量/价值/均价不同或缺失，请先核对，不自动覆盖历史来源"
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before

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

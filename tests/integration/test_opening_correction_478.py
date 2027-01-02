"""#478 期初更正：更正前后影响预览、只生效一次、影响范围阻断、历史期间只读与审计记录。

覆盖：
1. 无中间业务时预览给出更正前后对照（银行 100→200、存货 10 件 300→20 件 600、总资产 400→800），
   预览不落库；确认后新期初只生效一次，报表为 200/600/800，审计记录保留更正前后与影响期间；
2. 旧期初已影响后续业务（出库/业务凭证）时预览给出影响范围并标记不可执行，提交同样被拒；
3. 旧期初所在期间已月结、或新期初日期落在已月结期间时，预览标明历史期间只读且不可执行；
4. 不平、明细与总额不符、新期初有存货无明细、银行缓存对不上总账时预览列出原因且不落库；
5. 没有原期初时预览按新建口径返回，不落库；
6. 同日期更正：预览标可替换，确认按替换口径冲红旧期初、新期初同日生效。
"""
from datetime import date
from decimal import Decimal

import pytest

import models
from factories import api_create_bank_account, api_create_product
from helpers import make_headers
from models import OpeningBalance
from models_finance import AccountMove, AccountMoveLine, AccountPeriod, LedgerAccount

pytestmark = pytest.mark.integration

HEADERS = make_headers(operator="user", account_id=1)


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _opening_payload(opening_date, *, bank="0", inventory="0", paid="0", retained="0",
                     items=None, force=None):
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
        "retained_earnings": retained,
    }
    if items is not None:
        payload["items"] = items
    if force is not None:
        payload["force"] = bool(force)
    return payload


def _post_opening(client, payload):
    return client.post("/api/opening-balances", json=payload, headers=HEADERS)


def _preview(client, payload):
    return client.post("/api/opening-balances/preview", json=payload, headers=HEADERS)


def reviewed_opening_payload(client, payload, *, headers=HEADERS):
    """Explicitly use real preview evidence for a test's legitimate replacement.

    Never called by negative/replay fixture paths automatically.
    """
    body = {k: v for k, v in payload.items()
            if k not in {"force", "expected_current_ids", "expected_preview_fingerprint"}}
    response = client.post("/api/opening-balances/preview", json=body, headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["can_apply"] is True and result["requires_confirm"] is True, response.text
    assert result["date"] == body["date"]
    review = result["review"]
    assert review["expected_current_ids"] == [row["id"] for row in result["existing_openings"]]
    assert review["expected_current_ids"] and review["expected_preview_fingerprint"]
    return {**payload, "force": True,
            "expected_current_ids": review["expected_current_ids"],
            "expected_preview_fingerprint": review["expected_preview_fingerprint"]}


def _setup_product_and_bank(client, tag):
    bank_id, _ = api_create_bank_account(client, HEADERS)
    product_id, _ = api_create_product(
        client, HEADERS, name=f"期初更正商品-{tag}", sku=f"SKU-478-{tag}",
        purchase_price="30.00", sale_price="50.00", track_inventory=True, min_stock=0,
    )
    return bank_id, product_id


def _seed_january(client, product_id, *, bank="100.00", inventory="300.00", paid="400.00"):
    response = _post_opening(client, _opening_payload(
        "2026-01-01", bank=bank, inventory=inventory, paid=paid,
        items=[{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}],
        force=False,
    ))
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]


def _july_payload(product_id, *, force=None):
    return _opening_payload(
        "2026-07-01", bank="200.00", inventory="600.00", paid="800.00",
        items=[{"product_id": product_id, "quantity": 20, "unit_cost": "30.00"}],
        force=force,
    )


def _ledger_net(db, code):
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.state == "posted",
        LedgerAccount.code == code,
    ).all()
    return sum((Decimal(str(debit)) - Decimal(str(credit)) for debit, credit in rows),
               Decimal("0.00")).quantize(Decimal("0.01"))


def _bank_row(db, bank_id):
    return db.query(models.BankAccount).filter(models.BankAccount.id == bank_id).one()


def _inventory_row(db, product_id):
    return db.query(models.Inventory).filter(
        models.Inventory.account_id == 1,
        models.Inventory.product_id == product_id,
    ).one()


def _state_snapshot(client, db, bank_id, product_id):
    qty, value = Decimal("0"), Decimal("0")
    if product_id is not None:
        inventory = db.query(models.Inventory).filter(
            models.Inventory.account_id == 1,
            models.Inventory.product_id == product_id,
        ).first()
        if inventory is not None:
            qty = Decimal(str(inventory.quantity_l4))
            value = Decimal(str(inventory.total_value_l4))
    return {
        "active": [row["id"] for row in client.get("/api/opening-balances", headers=HEADERS).json()],
        "opening_moves": db.query(AccountMove).filter(
            AccountMove.source_type == "opening_balance").count(),
        "stock_moves": db.query(models.StockMove).filter(models.StockMove.account_id == 1).count(),
        "logs": db.query(models.OperationLog).count(),
        "bank": Decimal(str(_bank_row(db, bank_id).balance_l4)),
        "qty": qty,
        "value": value,
        "net_1002": _ledger_net(db, "1002"),
        "net_1405": _ledger_net(db, "1405"),
    }


def test_preview_before_after_without_writing_then_correction_applies_once(client, db):
    bank_id, product_id = _setup_product_and_bank(client, "preview-apply")
    old_id = _seed_january(client, product_id)
    db.expire_all()
    before_state = _state_snapshot(client, db, bank_id, product_id)

    preview = _preview(client, _july_payload(product_id))
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["action"] == "replace"
    assert body["can_apply"] is True
    assert body["requires_confirm"] is True
    assert body["has_existing"] is True
    assert body["impact"] is None
    assert body["impact_summary"] is None
    assert body["blocked_reasons"] == []
    assert body["check_failures"] == []
    assert body["balanced"] is True
    assert Decimal(str(body["total_assets"])) == Decimal("800.00")
    assert Decimal(str(body["total_liabilities"])) == Decimal("0.00")
    assert Decimal(str(body["total_equity"])) == Decimal("800.00")

    existing = body["existing_openings"]
    assert len(existing) == 1
    assert existing[0]["id"] == old_id
    assert existing[0]["date"] == "2026-01-01"
    assert Decimal(str(existing[0]["bank_balance"])) == Decimal("100.00")
    assert Decimal(str(existing[0]["inventory_value"])) == Decimal("300.00")
    assert Decimal(str(existing[0]["total_assets"])) == Decimal("400.00")

    before = body["before"]
    assert Decimal(str(before["opening_bank_balance"])) == Decimal("100.00")
    assert Decimal(str(before["opening_inventory_value"])) == Decimal("300.00")
    assert Decimal(str(before["opening_total_assets"])) == Decimal("400.00")
    assert Decimal(str(before["bank_accounts_total"])) == Decimal("100.00")
    assert Decimal(str(before["inventory_quantity"])) == Decimal("10")
    assert Decimal(str(before["inventory_stock_value"])) == Decimal("300.00")
    assert Decimal(str(before["ledger_1002"])) == Decimal("100.00")
    assert Decimal(str(before["ledger_1405"])) == Decimal("300.00")

    after = body["after"]
    assert after["date"] == "2026-07-01"
    assert Decimal(str(after["bank_balance"])) == Decimal("200.00")
    assert Decimal(str(after["inventory_value"])) == Decimal("600.00")
    assert Decimal(str(after["total_assets"])) == Decimal("800.00")
    assert Decimal(str(after["total_liabilities"])) == Decimal("0.00")
    assert Decimal(str(after["total_equity"])) == Decimal("800.00")
    assert Decimal(str(after["bank_accounts_total"])) == Decimal("200.00")
    assert Decimal(str(after["inventory_quantity"])) == Decimal("20")
    assert Decimal(str(after["inventory_stock_value"])) == Decimal("600.00")
    assert Decimal(str(after["ledger_1002"])) == Decimal("200.00")
    assert Decimal(str(after["ledger_1405"])) == Decimal("600.00")

    changes = body["changes"]
    assert Decimal(str(changes["bank_balance"])) == Decimal("100.00")
    assert Decimal(str(changes["inventory_value"])) == Decimal("300.00")
    assert Decimal(str(changes["inventory_quantity"])) == Decimal("10")
    assert Decimal(str(changes["total_assets"])) == Decimal("400.00")
    assert Decimal(str(changes["total_equity"])) == Decimal("400.00")

    assert body["affected_periods"] == [
        "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06", "2026-07",
    ]
    assert len(body["items"]) == 1
    assert body["items"][0]["product_id"] == product_id
    assert body["items"][0]["quantity"] == 20
    assert Decimal(str(body["items"][0]["amount"])) == Decimal("600.00")

    # 预览只读：状态一字未改
    assert _state_snapshot(client, db, bank_id, product_id) == before_state

    # 确认后走正式业务接口：新期初只生效一次
    accepted = _post_opening(client, {**_july_payload(product_id, force=True),
        "expected_current_ids": body["review"]["expected_current_ids"],
        "expected_preview_fingerprint": body["review"]["expected_preview_fingerprint"]})
    assert accepted.status_code == 200, accepted.text
    new_id = accepted.json()["data"]["id"]
    assert new_id != old_id

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == new_id and active[0]["date"] == "2026-07-01"
    db.expire_all()
    assert db.get(OpeningBalance, old_id).is_reversed is True

    bs = client.get("/api/financial-reports/balance-sheet",
                    params={"date": "2026-07-01"}, headers=HEADERS)
    assert bs.status_code == 200, bs.text
    report = bs.json()
    assert Decimal(str(report["monetary_funds"])) == Decimal("200.00")
    assert Decimal(str(report["inventory"])) == Decimal("600.00")
    assert Decimal(str(report["total_assets"])) == Decimal("800.00")
    assert Decimal(str(report["total_equity"])) == Decimal("800.00")

    logs = db.query(models.OperationLog).filter(
        models.OperationLog.account_id == 1,
        models.OperationLog.entity_type == "opening_balance",
    ).order_by(models.OperationLog.id.asc()).all()
    reverse_log = next(log for log in logs
                       if log.operation == "reverse" and log.entity_id == old_id)
    assert "冲红旧期初" in reverse_log.detail
    assert "更正" in reverse_log.detail
    create_log = next(log for log in logs
                      if log.operation == "create" and log.entity_id == new_id)
    assert "更正旧期初" in create_log.detail
    assert "银行 100.00 → 200.00" in create_log.detail
    assert "存货 300.00 → 600.00" in create_log.detail
    assert "总资产 400.00 → 800.00" in create_log.detail
    assert "2026-01~2026-07" in create_log.detail
    assert "核对总账、逐户银行、逐商品库存通过" in create_log.detail


def test_same_date_correction_preview_and_confirm_agree(client, db):
    """同日期更正：预览说可替换，确认走正式接口按替换口径生效，不再报 409。"""
    bank_id, product_id = _setup_product_and_bank(client, "same-date")
    old_id = _seed_january(client, product_id)
    db.expire_all()
    before_state = _state_snapshot(client, db, bank_id, product_id)

    payload = _opening_payload(
        "2026-01-01", bank="150.00", inventory="450.00", paid="600.00",
        items=[{"product_id": product_id, "quantity": 15, "unit_cost": "30.00"}],
    )
    preview = _preview(client, payload)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["action"] == "replace"
    assert body["can_apply"] is True
    assert body["requires_confirm"] is True
    assert body["has_existing"] is True
    assert body["blocked_reasons"] == []
    assert body["check_failures"] == []
    assert body["impact"] is None
    assert body["existing_openings"][0]["id"] == old_id
    assert body["existing_openings"][0]["date"] == "2026-01-01"
    assert body["after"]["date"] == "2026-01-01"
    assert Decimal(str(body["changes"]["bank_balance"])) == Decimal("50.00")
    assert Decimal(str(body["changes"]["inventory_value"])) == Decimal("150.00")
    assert Decimal(str(body["changes"]["total_assets"])) == Decimal("200.00")
    assert body["affected_periods"] == ["2026-01"]

    # 预览只读
    assert _state_snapshot(client, db, bank_id, product_id) == before_state

    # 确认：同日期替换成功，旧期初保留为历史，新期初同日生效且只计一次
    confirmed_payload = {**payload, "force": True,
        "expected_current_ids": body["review"]["expected_current_ids"],
        "expected_preview_fingerprint": body["review"]["expected_preview_fingerprint"]}
    accepted = _post_opening(client, confirmed_payload)
    assert accepted.status_code == 200, accepted.text
    new_id = accepted.json()["data"]["id"]
    assert new_id != old_id

    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == new_id and active[0]["date"] == "2026-01-01"
    db.expire_all()
    assert db.get(OpeningBalance, old_id).is_reversed is True
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("150.00")
    inv = _inventory_row(db, product_id)
    assert Decimal(str(inv.quantity_l4)) == Decimal("15")
    assert Decimal(str(inv.total_value_l4)) == Decimal("450.00")
    assert _ledger_net(db, "1002") == Decimal("150.00")
    assert _ledger_net(db, "1405") == Decimal("450.00")

    bs = client.get("/api/financial-reports/balance-sheet",
                    params={"date": "2026-01-01"}, headers=HEADERS)
    assert bs.status_code == 200, bs.text
    report = bs.json()
    assert Decimal(str(report["monetary_funds"])) == Decimal("150.00")
    assert Decimal(str(report["inventory"])) == Decimal("450.00")
    assert Decimal(str(report["total_assets"])) == Decimal("600.00")
    assert Decimal(str(report["total_equity"])) == Decimal("600.00")

    create_log = db.query(models.OperationLog).filter(
        models.OperationLog.account_id == 1,
        models.OperationLog.entity_type == "opening_balance",
        models.OperationLog.operation == "create",
        models.OperationLog.entity_id == new_id,
    ).one()
    assert "更正旧期初" in create_log.detail
    assert "冲红旧期初" in create_log.detail
    assert "2026-01" in create_log.detail


def test_preview_blocked_when_old_opening_has_downstream_business(client, db, monkeypatch):
    bank_id, product_id = _setup_product_and_bank(client, "blocked")
    old_id = _seed_january(client, product_id)

    from factories import api_create_customer
    from tests.integration.test_action_receipt_edge_review_0d2c519 import _capture, _exact
    customer_id, _ = api_create_customer(client, HEADERS, name="期初更正测试客户")

    sale = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": "INV-478-OUT-001",
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": "100.00",
        "tax_rate": "0",
        "tax_amount": "0",
        "partner_id": customer_id,
        "counterparty_name": "期初更正测试客户",
        "seller_name": "本公司",
        "buyer_name": "期初更正测试客户",
        "issue_date": "2026-02-10",
        "business_date": "2026-02-10",
        "sale_order_action": "auto_create",
        "items": [{
            "product_id": product_id, "quantity": 2,
            "unit_price": "50.00", "tax_rate": "0",
        }],
    }, headers=HEADERS)
    assert sale.status_code in (200, 201), sale.text
    db.expire_all()
    snapshot = _state_snapshot(client, db, bank_id, product_id)
    assert snapshot["qty"] == Decimal("8")

    seen = _capture(monkeypatch)
    preview = _preview(client, _july_payload(product_id))
    assert preview.status_code == 200, preview.text
    body = _exact(preview, seen)
    assert body["action"] == "blocked"
    assert body["can_apply"] is False
    assert body["has_existing"] is True
    impact = body["impact"]
    assert impact is not None
    assert impact["outbound_stock_moves"] >= 1
    assert impact["business_moves"] >= 1
    assert "后续出库" in body["impact_summary"]
    assert "已过账业务凭证" in body["impact_summary"]
    assert any(reason["kind"] == "impact" and body["impact_summary"] in reason["message"]
               for reason in body["blocked_reasons"])
    assert body["existing_openings"][0]["id"] == old_id

    # 预览与提交同一判断：force 也绕不过
    rejected = _post_opening(client, _july_payload(product_id, force=True))
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "OPENING_BALANCE_REBUILD_BLOCKED"

    assert _state_snapshot(client, db, bank_id, product_id) == snapshot


def test_preview_blocks_closed_period_and_new_date_in_closed_month(client, db):
    bank_id, product_id = _setup_product_and_bank(client, "closed")
    old_id = _post_opening(client, _opening_payload(
        "2026-01-01", bank="100.00", paid="100.00", force=False,
    )).json()["data"]["id"]
    from finance_integration import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, 1)
    db.add(AccountPeriod(
        ledger_id=ledger_id, name="2026-01",
        date_start=date(2026, 1, 1), date_end=date(2026, 1, 31),
        state="closed", cost_closed=True, profit_closed=True,
    ))
    db.commit()
    db.expire_all()
    snapshot = _state_snapshot(client, db, bank_id, product_id)

    preview = _preview(client, _opening_payload("2026-07-01", bank="200.00", paid="200.00"))
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["action"] == "blocked"
    assert body["can_apply"] is False
    assert body["impact"]["closed_periods"] == ["2026-01"]
    assert "已月结期间 2026-01" in body["impact_summary"]
    assert any(reason["kind"] == "impact" for reason in body["blocked_reasons"])

    # 新期初日期落在已月结月份：历史期间只读，预览先标出来
    closed_target = _preview(client, _opening_payload(
        "2026-01-15", bank="200.00", paid="200.00"))
    assert closed_target.status_code == 200, closed_target.text
    closed_body = closed_target.json()
    assert closed_body["can_apply"] is False
    assert any(reason.get("code") == "PERIOD_CLOSED"
               and "历史期间只读" in reason["message"]
               for reason in closed_body["blocked_reasons"])

    rejected = _post_opening(client, _opening_payload(
        "2026-01-15", bank="200.00", paid="200.00", force=True))
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "PERIOD_CLOSED"

    db.expire_all()
    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == old_id
    assert db.get(OpeningBalance, old_id).is_reversed is False
    assert _state_snapshot(client, db, bank_id, product_id) == snapshot


def test_preview_reports_validation_and_precheck_failures_without_writing(client, db, monkeypatch):
    bank_id, product_id = _setup_product_and_bank(client, "failures")
    old_id = _seed_january(client, product_id)
    db.expire_all()
    snapshot = _state_snapshot(client, db, bank_id, product_id)

    from tests.integration.test_action_receipt_edge_review_0d2c519 import _capture, _exact
    seen = _capture(monkeypatch)
    unbalanced = _preview(client, _opening_payload("2026-07-01", bank="200.00", paid="100.00"))
    assert unbalanced.status_code == 200, unbalanced.text
    body = _exact(unbalanced, seen)
    assert body["balanced"] is False
    assert body["can_apply"] is False
    assert any(reason.get("code") == "BALANCE_SHEET_UNBALANCED"
               for reason in body["blocked_reasons"])

    items_mismatch = _preview(client, _opening_payload(
        "2026-07-01", inventory="299.00", paid="299.00",
        items=[{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}]))
    assert items_mismatch.status_code == 200, items_mismatch.text
    mismatch_body = _exact(items_mismatch, seen)
    assert mismatch_body["can_apply"] is False
    assert any(reason.get("code") == "BALANCE_SHEET_UNBALANCED"
               and "1.00" in reason["message"]
               for reason in mismatch_body["blocked_reasons"])

    no_items = _preview(client, _opening_payload(
        "2026-07-01", inventory="600.00", paid="600.00"))
    assert no_items.status_code == 200, no_items.text
    no_items_body = _exact(no_items, seen)
    assert no_items_body["can_apply"] is False
    assert any(failure["kind"] == "inventory" and "没有逐商品明细" in failure["message"]
               for failure in no_items_body["check_failures"])

    all_zero = _preview(client, _opening_payload("2026-07-01"))
    assert all_zero.status_code == 200, all_zero.text
    zero_body = _exact(all_zero, seen)
    assert zero_body["can_apply"] is False
    assert any("全部为 0" in reason["message"]
               for reason in zero_body["blocked_reasons"])

    db.expire_all()
    assert _state_snapshot(client, db, bank_id, product_id) == snapshot

    bank_row = _bank_row(db, bank_id)
    bank_row.balance_l4 = Decimal("50.00")
    db.commit()
    db.expire_all()
    broken_state = _state_snapshot(client, db, bank_id, product_id)
    broken = _preview(client, _july_payload(product_id))
    assert broken.status_code == 200, broken.text
    broken_body = _exact(broken, seen)
    assert broken_body["can_apply"] is False
    assert any(failure["kind"] == "bank" and "逐户银行核对不一致" in failure["message"]
               for failure in broken_body["check_failures"])
    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == old_id
    assert db.get(OpeningBalance, old_id).is_reversed is False
    assert db.query(AccountMove).filter(AccountMove.source_type == "opening_balance").count() == 1
    assert _state_snapshot(client, db, bank_id, product_id) == broken_state


def test_rebuild_rejects_extra_opening_move_in_affected_month(client, db):
    """更正后逐月复核：影响期间中途多出一张期初类凭证，即使累计净额凑对也要拒绝。"""
    from account_codes import BANK_DEPOSITS, PAID_IN_CAPITAL
    from finance_integration import get_existing_ledger_id

    bank_id, product_id = _setup_product_and_bank(client, "month-review")
    old_id = _seed_january(client, product_id)
    ledger_id = get_existing_ledger_id(db, 1)
    bank_account = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == BANK_DEPOSITS).one()
    capital_account = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == PAID_IN_CAPITAL).one()
    extra_move = AccountMove(
        ledger_id=ledger_id, name="TEST-478-EXTRA", move_type="general",
        date_l1=date(2026, 2, 15), state="draft",
        source_type="opening_balance", is_reversal=False,
    )
    db.add(extra_move)
    db.flush()
    db.add(AccountMoveLine(
        move_id=extra_move.id, ledger_account_id=bank_account.id,
        debit_l2=Decimal("50.00"), credit_l2=Decimal("0.00")))
    db.add(AccountMoveLine(
        move_id=extra_move.id, ledger_account_id=capital_account.id,
        debit_l2=Decimal("0.00"), credit_l2=Decimal("50.00")))
    bank_row = _bank_row(db, bank_id)
    bank_row.balance_l4 = Decimal("150.00")
    db.flush()
    extra_move.state = "posted"
    db.commit()
    db.expire_all()
    moves_before = db.query(AccountMove).filter(AccountMove.source_type == "opening_balance").count()

    rejected = _post_opening(client, _july_payload(product_id, force=True))
    assert rejected.status_code == 409, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "OPENING_BALANCE_REBUILD_CHECK_FAILED"
    assert "期初更正后复核 2026-02 期末" in error["data"]["details"]
    assert "预期 0.00" in error["data"]["details"]

    db.expire_all()
    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert len(active) == 1 and active[0]["id"] == old_id
    assert db.get(OpeningBalance, old_id).is_reversed is False
    assert db.query(AccountMove).filter(AccountMove.source_type == "opening_balance").count() == moves_before
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("150.00")


def test_preview_without_existing_opening_is_create_mode_and_readonly(client, db):
    bank_id, product_id = _setup_product_and_bank(client, "create-mode")
    payload = _opening_payload(
        "2026-01-01", bank="100.00", inventory="300.00", paid="400.00",
        items=[{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}],
    )
    preview = _preview(client, payload)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["action"] == "create"
    assert body["can_apply"] is True
    assert body["requires_confirm"] is False
    assert body["has_existing"] is False
    assert body["existing_openings"] == []
    assert body["before"] is None
    assert body["changes"] is None
    assert body["impact"] is None
    assert Decimal(str(body["after"]["bank_balance"])) == Decimal("100.00")
    assert Decimal(str(body["after"]["inventory_value"])) == Decimal("300.00")
    assert Decimal(str(body["after"]["total_assets"])) == Decimal("400.00")
    assert Decimal(str(body["after"]["bank_accounts_total"])) == Decimal("100.00")
    assert body["affected_periods"] == ["2026-01"]

    assert db.query(OpeningBalance).filter(OpeningBalance.account_id == 1).count() == 0
    assert db.query(AccountMove).filter(AccountMove.source_type == "opening_balance").count() == 0
    assert db.query(models.OperationLog).filter(
        models.OperationLog.entity_type == "opening_balance").count() == 0
    assert Decimal(str(_bank_row(db, bank_id).balance_l4)) == Decimal("0.00")

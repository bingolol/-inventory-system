"""Actual opening writes and reports preserve signed amounts and source identity."""
from decimal import Decimal

from account_codes import INVENTORY_GOODS, PAID_IN_CAPITAL, PROFIT_DISTRIBUTION
from factories import api_create_product
from helpers import get_account_id, make_headers
from models import OpeningBalance, StockMove
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_opening_balance_inventory_items import _net, _opening


def test_opening_loss_and_inventory_use_same_original_field_mapping(client, db, fresh_tables):
    aid = get_account_id()
    headers = make_headers(account_id=aid)
    product, _ = api_create_product(client, headers)
    items = [{"product_id": product, "quantity": 2, "unit_cost": "50.00"}]

    db.rollback()
    before = _physical_snapshot(db.get_bind())
    # The proposed overall balance is internally balanced, but the actual
    # item total differs from the proposed opening inventory by one unit of money.
    rejected = _opening(client, headers, inventory_value="99", paid_in_capital="119",
                        retained_earnings="-20", items=items)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "BALANCE_SHEET_UNBALANCED"
    assert rejected.json()["error"]["data"]["difference"] == "1.00"
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

    created = _opening(client, headers, inventory_value="100", paid_in_capital="120",
                       retained_earnings="-20", items=items)
    assert created.status_code == 200, created.text
    opening_id = created.json()["data"]["id"]
    db.rollback()
    opening = db.query(OpeningBalance).filter_by(id=opening_id, account_id=aid).one()
    assert (opening.inventory_value_l1, opening.paid_in_capital_l1, opening.retained_earnings_l1) == (
        Decimal("100"), Decimal("120"), Decimal("-20"))
    movement = db.query(StockMove).filter_by(account_id=aid, product_id=product,
                                            source_type="product_opening", source_id=opening_id).one()
    assert (movement.quantity_l1, movement.total_cost_l2) == (Decimal("2"), Decimal("100"))
    assert _net(db, INVENTORY_GOODS) == (Decimal("100"), Decimal("0"))
    assert _net(db, PAID_IN_CAPITAL) == (Decimal("0"), Decimal("120"))
    assert _net(db, PROFIT_DISTRIBUTION) == (Decimal("20"), Decimal("0"))

    sheet = client.get("/api/financial-reports/balance-sheet",
                       params={"date": "2026-06-30"}, headers=headers)
    assert sheet.status_code == 200, sheet.text
    assert Decimal(str(sheet.json()["retained_earnings"])) == Decimal("-20")
    assert Decimal(str(sheet.json()["inventory"])) == Decimal("100")
    assert Decimal(str(sheet.json()["total_equity"])) == Decimal("100")
    assert sheet.json()["balanced"] is True

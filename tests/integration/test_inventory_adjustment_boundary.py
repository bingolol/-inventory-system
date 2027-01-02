"""Actual inventory adjustment reads must not depend on the product write command."""
import builtins
from decimal import Decimal

from account_codes import INVENTORY_GOODS, PENDING_PROPERTY_GAINS_LOSSES
from factories import api_create_product, api_create_opening_stock
from helpers import get_account_id, make_headers
from models import StockMove
from tests.integration.test_inventory_approval import _net
from tests.integration.test_ledger_identity import _new, _physical_snapshot, _scoped


def test_adjustment_read_authority_is_independent_of_product_commands(client, db, fresh_tables, monkeypatch):
    aid = get_account_id()
    headers = make_headers(account_id=aid)
    product, _ = api_create_product(client, headers)
    api_create_opening_stock(client, headers, [(product, 1, "60")], date="2026-06-14")
    assert _net(db, INVENTORY_GOODS) == (Decimal("60"), Decimal("0"))
    assert _net(db, PENDING_PROPERTY_GAINS_LOSSES) == (Decimal("0"), Decimal("0"))
    original_import = builtins.__import__

    def reject_reverse_dependency(name, globals=None, locals=None, fromlist=(), level=0):
        owners = {"product_commands", "product_master_commands", "inventory_adjustment_commands"}
        if ((globals or {}).get("__name__") in {"services.inventory_adjustment_source", "commands.impact_inventory_adjustment"}
                and (name.removeprefix("commands.") in owners or (name == "commands" and owners.intersection(fromlist)))):
            raise AssertionError("inventory source or impact depends on its write command")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", reject_reverse_dependency)
    path = f"/api/inventory/{product}"
    gain = client.put(path, headers=headers, json={
        "quantity": 4, "unit_cost": "60", "adjust_date": "2026-06-15",
        "reason": "合成盘盈三件", "idempotency_key": "stock-boundary-gain", "approved": False, "gain_account_code": "6601",
    })
    assert gain.status_code == 200, gain.text
    gain_id = gain.json()["adjustment_id"]
    gain_receipt = gain.json()["adjustment_receipt"]["original_receipt"]
    assert (gain_receipt["direction"], Decimal(gain_receipt["amount"])) == ("gain", Decimal("180"))

    loss_facts = {
        "quantity": 3, "adjust_date": "2026-06-16", "reason": "合成盘亏一件",
        "idempotency_key": "stock-boundary-loss", "approved": False, "gain_account_code": "6601",
    }
    loss = client.put(path, headers=headers, json=loss_facts)
    assert loss.status_code == 200, loss.text
    loss_id = loss.json()["adjustment_id"]
    receipt_path = f"{path}/adjustments/{loss_id}"
    receipt_response = client.get(receipt_path, headers=headers)
    assert receipt_response.status_code == 200, receipt_response.text
    receipt = receipt_response.json()["original_receipt"]
    assert (receipt["product_id"], receipt["direction"], Decimal(receipt["amount"]),
            Decimal(receipt["delta"])) == (product, "loss", Decimal("60"), Decimal("-1"))
    assert receipt["adjust_date"] == "2026-06-16"
    assert receipt["transition_voucher_id"] != gain_receipt["transition_voucher_id"]
    assert receipt["approval_voucher_id"] is None

    approved = client.post(f"{path}/approve", headers=headers, json={
        "adj_id": loss_id, "disposition": "management", "approve_date": "2026-06-16",
        "gain_account_code": "6601",
    })
    assert approved.status_code == 200, approved.text
    assert approved.json()["direction"] == "loss"
    after_approval = client.get(receipt_path, headers=headers)
    assert after_approval.status_code == 200, after_approval.text
    assert after_approval.json()["original_receipt"] == receipt
    assert after_approval.json()["current"]["approval_voucher_id"] == approved.json()["move_id"]

    reversed_response = client.post(f"{receipt_path}/reverse", headers=headers,
                                    json={"reason": "合成盘亏原事实更正"})
    assert reversed_response.status_code == 200, reversed_response.text
    final = client.get(receipt_path, headers=headers)
    assert final.status_code == 200, final.text
    assert final.json()["original_receipt"] == receipt
    current = final.json()["current"]
    assert current["posting_status"] == "reversed" and current["reversed"] is True
    assert current["approval_voucher_id"] is None
    assert (Decimal(current["quantity"]), Decimal(current["total_value"])) == (
        Decimal("4"), Decimal("240"))
    db.expire_all()
    moves = db.query(StockMove).filter_by(account_id=aid, product_id=product).order_by(StockMove.id).all()
    assert [(m.quantity_l1, m.total_cost_l2) for m in moves] == [
        (Decimal("1"), Decimal("60")), (Decimal("3"), Decimal("180")),
        (Decimal("-1"), Decimal("60")), (Decimal("1"), Decimal("60")),
    ]
    debit, credit = _net(db, INVENTORY_GOODS)
    assert debit - credit == Decimal("240")
    debit, credit = _net(db, PENDING_PROPERTY_GAINS_LOSSES)
    assert debit - credit == Decimal("-180")  # Only the separate, still-unapproved gain remains.

    other = _new(client, "stock-boundary-other")
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    denied = _scoped(client, "GET", receipt_path, other)
    assert denied.status_code == 422, denied.text
    assert denied.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "原流水/原商品未唯一核实" in denied.json()["error"]["message"]
    assert "original_receipt" not in denied.json()
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

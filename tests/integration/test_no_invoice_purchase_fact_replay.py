"""按已保存的事实核对同键重放，不把更正当幂等成功。"""
from decimal import Decimal as D

import models
from factories import api_create_product, api_create_supplier, headers
from helpers import get_account_id
from models_finance import AccountMove, AccountMoveLine
from mcp_server import tools


def test_replay_requires_same_purchase_and_lines(client, db, fresh_tables):
    h = headers()
    sid, _ = api_create_supplier(client, h, name="虚构配件商")
    pid, _ = api_create_product(client, h, name="虚构配件", track_inventory=True)
    other, _ = api_create_product(client, h, name="虚构另一配件", track_inventory=True)
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": tools.get_connection_context({})["identity"]["instance_id"]})
    url = "/api/purchases/no-invoice"
    original = dict(supplier_id=sid, business_date="2026-09-16", payment_status="unpaid", payment_method="company",
                    purpose="materials", idempotency_key="fake-materials", items=[
                        {"product_id": pid, "quantity": 3, "unit_price": "44.25"}])
    created = client.post(url, headers=h, json=original)
    assert created.status_code == 200
    order = created.json()["data"]["purchase_id"]

    def snapshot():
        db.expire_all()
        tables = (models.PurchaseOrder, models.PurchaseItem, models.Inventory, models.StockMove,
                  models.Payment, models.BankTransaction, models.Invoice, AccountMove, AccountMoveLine)
        return tuple(tuple(db.execute(t.__table__.select().order_by(t.id)).fetchall()) for t in tables)

    before = snapshot()
    same = {**original, "items": [dict(product_id=pid, quantity=3, unit_price="44.250000")]}
    replay = tools.create_no_invoice_purchase(dict(**same, dry_run=True))
    assert replay["status"] == "already_recorded" and replay["original_purchase"]["purchase_id"] == order
    assert "没有新增" in replay["message"] and D(str(replay["amount_with_tax"])) == D("132.75")
    assert client.post(url, headers=h, json=same).json()["data"]["idempotent_replay"]
    assert snapshot() == before
    for changes in ({"business_date": "2026-09-17"}, {"purpose": "resale"},
                    {"items": [dict(product_id=other, quantity=3, unit_price="44.25")]},
                    {"items": [dict(product_id=pid, quantity=5, unit_price="26.55")]},
                    {"items": [dict(product_id=pid, quantity=4, unit_price="44.25")]}):
        blocked = client.post(url, headers=h, json={**original, **changes})
        assert blocked.status_code == 409
        assert "DUPLICATE_ENTRY" in blocked.text and "未修改" in blocked.text
        assert snapshot() == before

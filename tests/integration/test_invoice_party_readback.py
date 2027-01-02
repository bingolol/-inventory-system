"""Invoice names come from exact stored source, never from current account names."""
import models
from factories import api_create_customer, api_create_product, api_create_sale
from helpers import get_entity_id, make_headers


def test_original_invoice_party_names_exact_and_ledger_scoped(client, db, fresh_tables):
    h = make_headers(account_id=1)
    customer_id, _ = api_create_customer(client, h, name="合成交易相对方")
    product_id, _ = api_create_product(client, h, name="合成已开票服务", track_inventory=False)
    _, response = api_create_sale(client, h, product_id, customer_id, unit_price="100.00", tax_rate=0.03,
        business_date="2026-06-19", counterparty_name="合成交易相对方", partner_id=customer_id,
        seller_name="原始销方真实名称", buyer_name="原始买方真实名称")
    invoice_id = get_entity_id(response)
    row = db.get(models.Invoice, invoice_id)
    assert row.seller_name == "原始销方真实名称" and row.buyer_name == "原始买方真实名称"
    detail = client.get(f"/api/invoices/{invoice_id}", headers=h)
    assert detail.status_code == 200, detail.text
    assert detail.json()["id"] == invoice_id
    assert (detail.json()["seller_name"],detail.json()["buyer_name"]) == (row.seller_name,row.buyer_name)
    assert detail.json()["counterparty_name"] == "合成交易相对方"
    listed = client.get("/api/invoices", headers=h)
    assert listed.status_code == 200, listed.text
    item = next(item for item in listed.json()["items"] if item["id"] == invoice_id)
    assert (item["seller_name"],item["buyer_name"]) == (row.seller_name,row.buyer_name)
    created = client.post("/api/accounts", headers=h, json={"name":"合成不同账本","type":"company",
        "code":"PARTY-OTHER","taxpayer_type":"small_scale","urban_tax_rate_tier":"city"})
    assert created.status_code == 200, created.text
    other = created.json()["id"]
    cross = client.get(f"/api/invoices/{invoice_id}",headers=make_headers(account_id=other))
    assert cross.status_code == 404, cross.text
    assert cross.json()["error"]["code"] == "INVOICE_NOT_FOUND"
    assert "原始销方真实名称" not in cross.text and "原始买方真实名称" not in cross.text
    # A genuine old invoice lacking names stays unknown/blank, not guessed
    # from the account label or the counterparty's current master record.
    db.load_history((row,{"seller_name":"","buyer_name":""}))
    legacy = client.get(f"/api/invoices/{invoice_id}",headers=h)
    assert legacy.status_code == 200, legacy.text
    assert (legacy.json()["seller_name"],legacy.json()["buyer_name"]) == ("","")
    assert legacy.json()["counterparty_name"] == "合成交易相对方"

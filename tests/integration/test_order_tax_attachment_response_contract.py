"""Actual route payloads consumed by the reviewed sale detail and enum store."""
from decimal import Decimal as D

from fastapi.encoders import jsonable_encoder

from enums import ALL_ENUMS, ENUM_LABELS
from tests.integration.test_report_trace_invoice_master_scope import _sale
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import (
    _another_book, _ok, _scope, _snapshot,
)


def test_reviewed_sale_detail_real_selected_order_fields_and_foreign_order_denied(client, db):
    a=_scope(client)
    b=_another_book(client,a,"reviewed-return-sale")
    own=_sale(client,db,a,"A",D("100.00"))
    other=_sale(client,db,b,"B",D("301.00"))
    db.rollback()
    before=_snapshot(db.get_bind())
    for scope,facts in ((a,own),(b,other)):
        response=_ok(client.get(f"/api/sales/{facts['order_id']}",headers=scope))
        assert response["id"]==facts["order_id"] and response["status"]=="completed"
        assert response["order_no"] and response["customer_name"]==facts["customer_name"]
        assert response["business_date"].startswith("2026-03-10")
        item,=response["items"]
        assert (item["product_id"],item["product_name"],item["quantity"])==(
            facts["product_id"],facts["product_name"],1)
        assert D(str(item["total_price"]))==facts["net"]
        assert D(str(response["total_price"]))==facts["net"]*D("1.01")
    denied=client.get(f"/api/sales/{other['order_id']}",headers=a)
    assert denied.status_code==404 and denied.json()["error"]["code"]=="ORDER_NOT_FOUND"
    assert _snapshot(db.get_bind())==before


def test_reviewed_enum_actual_envelope_preserves_complete_authoritative_catalog(client):
    raw=_ok(client.get("/api/enums"))
    assert raw==jsonable_encoder({"values":ALL_ENUMS,"labels":ENUM_LABELS})
    assert raw["values"]["declaration_tax_type"]==["vat","surcharge","income_tax"]
    assert "declaration_tax_type" not in raw["labels"]
    assert raw["labels"]["payment_tax_type"] == ENUM_LABELS["payment_tax_type"]
    assert set(raw["labels"]["payment_tax_type"]) == set(raw["values"]["payment_tax_type"])

"""VAT report must not hide a real booked return behind blue-invoice reclassification."""
from decimal import Decimal
from uuid import uuid4

import pytest

import models
from helpers import get_account_id, get_entity_id
from tests.integration.test_invoice_to_sale_order import (
    _business_rows, _h, _invoice, _post, _posted_voucher,
)
from tests.integration.test_sale_invoice_coverage import _link, _seed_no_invoice
from tests.integration.test_red_invoice_lines import _post_red, _red_items

pytestmark = pytest.mark.integration


def _setup(client, db):
    payload, oid = _seed_no_invoice(client, db)
    blue = _link(payload, oid, quantity=4, rate=Decimal(".01"))
    result = _post(client, blue)
    assert result.status_code == 200, result.text
    invoice = _invoice(db, get_account_id(), blue)
    return payload, oid, invoice


def _vat(client, db, quarter):
    before = _business_rows(db)
    result = client.get(f"/api/tax-report?year=2026&quarter={quarter}", headers=_h())
    assert _business_rows(db) == before
    return result


def _expect_amounts(response, net, tax):
    assert response.status_code == 200, response.text
    assert (Decimal(str(response.json()["output_total"])), Decimal(str(response.json()["output_tax_l1"]))) == (
        Decimal(net), Decimal(tax))


def _require_review(response):
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "REPORT_CONTRACT_INVALID"
    assert "已过账退货单" in response.text and "红票" in response.text and "不自动猜税" in response.text


def _return(client, db, payload, oid, day, red_id=None):
    request = {"items":[{"product_id":payload["items"][0]["product_id"], "quantity":2}],
               "return_date":day,"reason":"实际合成退货","idempotency_key":uuid4().hex}
    if red_id is not None:
        request["red_invoice_id"] = red_id
    result = client.post(f"/api/sales/{oid}/return", headers=_h(), json=request)
    assert result.status_code == 200, result.text
    db.expire_all()
    doc = db.query(models.SaleReturn).filter_by(original_order_id=oid).one()
    assert doc.status == "posted" and doc.total_with_tax_l1 == Decimal("202")
    lines = _posted_voucher(db, get_account_id(), "sale_return", doc.id)
    assert lines["6001"] == (Decimal("200"), Decimal("0"))
    assert lines["222103"] == (Decimal("2"), Decimal("0"))
    assert lines["1122"] == (Decimal("0"), Decimal("202"))
    return doc


@pytest.mark.parametrize("day", ("2026-06-20", "2026-07-20"))
def test_actual_return_without_red_requires_only_affected_period_review(client,db,fresh_tables,day):
    payload, oid, _ = _setup(client,db)
    _expect_amounts(_vat(client,db,2), "1000","10")
    _return(client,db,payload,oid,day)
    if day.startswith("2026-06"):
        _require_review(_vat(client,db,2))
    else:
        _expect_amounts(_vat(client,db,2),"1000","10")
        _require_review(_vat(client,db,3))
    before = _business_rows(db)
    result = _post(client, _link(payload,oid,quantity=6,rate=Decimal(".01")))
    assert result.status_code == 422 and "原销售已有退货" in result.text
    assert _business_rows(db) == before


def test_draft_red_not_financial_and_actual_red_return_already_included(client,db,fresh_tables):
    payload, oid, blue = _setup(client,db)
    red = _post_red(client,blue,_red_items(blue,[(0,2,"-200","-2","-202")]),
                    change_date="2026-06-20",tax_rate=".01")
    assert red.status_code == 200,red.text
    iid = get_entity_id(red.json())
    db.expire_all()
    original = db.get(models.Invoice,iid)
    assert original.booked_date_l1 is None
    assert db.query(models.SaleReturn).filter_by(original_order_id=oid).count() == 0
    _expect_amounts(_vat(client,db,2),"1000","10")
    document = _return(client,db,payload,oid,"2026-06-20",red_id=iid)
    db.expire_all()
    assert db.get(models.Invoice,iid).booked_date_l1.isoformat() == "2026-06-20"
    allocation = db.query(models.ReturnAllocation).filter_by(return_type="sale_return",return_id=document.id).one()
    assert allocation.basis_json["red_invoice_id"] == iid
    _expect_amounts(_vat(client,db,2),"800","8")

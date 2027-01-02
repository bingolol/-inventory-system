"""Exact public GET JSON: compare real source before existing serialization."""
from copy import deepcopy
import json

from fastapi.encoders import jsonable_encoder
import pytest
from pydantic import TypeAdapter, ValidationError

from factories import api_create_product
from helpers import make_headers, get_account_id
from schemas.inventory_adjustment import InventoryAdjustmentReadOut
from schemas.tax_declaration_versions import (
    VATDeclarationVersionOut, SurchargeDeclarationVersionOut,
    IncomeTaxDeclarationVersionOut, TaxDeclarationVersionListOut,
)
from services import inventory_adjustment_source, tax_declaration_versions
from tests.integration.test_ledger_identity import _new, _scoped
from tests.integration.test_tax_declaration_revision_sources import _vat, _surcharge


def _capture(monkeypatch, module, name):
    original = getattr(module, name)
    seen = []

    def record(*args, **kwargs):
        raw = original(*args, **kwargs)
        seen.append(deepcopy(raw))
        return raw

    monkeypatch.setattr(module, name, record)
    return seen


def _same_json(response, raw):
    assert response.status_code == 200, response.text
    # Match the old FastAPI raw-dictionary encoding exactly (numeric types,
    # null, omitted-vs-present keys, date strings and nested original facts).
    def dump(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert dump(response.json()) == dump(jsonable_encoder(raw))
    return response.json()


def test_inventory_adjustment_exact_original_current_missing_and_cross_scope(client, db, fresh_tables, monkeypatch):
    seen = _capture(monkeypatch, inventory_adjustment_source, "read_by_reference")
    h = make_headers(account_id=1)
    p, _ = api_create_product(client, h, name="合成精确盘点原单")
    invalid = client.get(f"/api/inventory/{p}/adjustments/999999", headers=h)
    assert invalid.status_code in (404, 422) and not seen, invalid.text
    created = client.put(f"/api/inventory/{p}", headers=h, json={
        "quantity": 3, "unit_cost": "60", "adjust_date": "2026-08-15",
        "reason": "实际合成盘盈", "idempotency_key": "typed-inv-original",
        "approved": False,
    })
    assert created.status_code == 200, created.text
    adj = created.json()["adjustment_id"]
    path = f"/api/inventory/{p}/adjustments/{adj}"
    before = len(seen)
    initial = client.get(path, headers=h)
    assert len(seen) == before + 1
    first = _same_json(initial, seen[-1])
    assert first["found"] is True and first["original_receipt"]["product_id"] == p
    assert first["original_receipt"]["adjustment_id"] == adj
    assert first["original_receipt"]["approval_voucher_id"] is None
    assert first["current"]["posting_status"] == "posted"
    approved = client.post(f"/api/inventory/{p}/approve", headers=h, json={
        "adj_id": adj, "disposition": "gain", "approve_date": "2026-08-15",
        "gain_account_code": "6601",
    })
    assert approved.status_code == 200, approved.text
    updated = _same_json(client.get(path, headers=h), seen[-1])
    assert updated["original_receipt"] == first["original_receipt"]
    assert updated["current"]["approval_voucher_id"] == approved.json()["move_id"]
    reversed_response = client.post(f"{path}/reverse", headers=h, json={"reason": "合成原单复核冲回"})
    assert reversed_response.status_code == 200, reversed_response.text
    final = _same_json(client.get(path, headers=h), seen[-1])
    assert final["original_receipt"] == first["original_receipt"]
    assert final["current"]["reversed"] is True and final["current"]["posting_status"] == "reversed"
    other = _new(client, "typed-inventory-cross")
    before = len(seen)
    denied = _scoped(client, "GET", path, other)
    assert denied.status_code in (404, 422) and len(seen) == before, denied.text
    assert "original_receipt" not in denied.json()
    wrong, _ = api_create_product(client, h, name="合成其他商品")
    denied = client.get(f"/api/inventory/{wrong}/adjustments/{adj}", headers=h)
    assert denied.status_code in (404, 422) and len(seen) == before, denied.text
    with pytest.raises(ValidationError):
        InventoryAdjustmentReadOut.model_validate({**first, "extra": "must not silently drop"})


def test_tax_versions_exact_all_three_types_history_empty_cross_scope(client, db, fresh_tables, monkeypatch):
    seen = _capture(monkeypatch, tax_declaration_versions, "revision_history")
    h = make_headers(account_id=1)
    path = "/api/tax/declaration-versions"
    period = "2026-Q2"
    types = ("vat", "surcharge", "income_tax")
    for kind in types:
        assert _same_json(client.get(path, headers=h, params={"period": period, "tax_type": kind}), seen[-1]) == []

    vat = _vat(client, period, "100.12", "合成原VAT税务回执", "2026-07-15")
    assert vat.status_code == 200, vat.text
    vat_id = vat.json()["data"]["id"]
    surcharge = _surcharge(client, city="7.12", education="3", local="2", vat_id=vat_id)
    assert surcharge.status_code == 200, surcharge.text
    cit = client.post("/api/tax/income-tax-declaration", headers=h, json={
        "period": period, "actual_tax_payable": "12.34", "declared_prepaid_cumulative": "0",
        "tax_supplement": "12.34", "reduction_amount": "0", "special_business_prepaid": "0",
        "source_evidence": "合成所得税原申报回执", "declared_at": "2026-07-15",
    })
    assert cit.status_code == 200, cit.text
    # Create a real immutable subsequent VAT version; old values must remain readable.
    updated = _vat(client, period, "110.23", "合成新VAT回执", "2026-07-16", force=True, expected=vat_id)
    assert updated.status_code == 200, updated.text
    actual = {}
    actual_raw = {}
    for kind in types:
        response = client.get(path, headers=h, params={"period": period, "tax_type": kind})
        rows = _same_json(response, seen[-1])
        actual[kind] = rows
        actual_raw[kind] = seen[-1]
        assert all(row["account_id"] == get_account_id() and row["period"] == period for row in rows)
        assert "revision_request_digest" not in rows[-1]
        assert len([row for row in rows if row["is_current"] is True]) == 1
    assert len(actual["vat"]) == 2 and actual["vat"][0]["id"] == vat_id
    assert actual["vat"][0]["declared_vat_l1"] == 100.12 and actual["vat"][1]["declared_vat_l1"] == 110.23
    assert actual["surcharge"][0]["urban_construction_tax_l1"] == 7.12
    assert actual["income_tax"][0]["actual_tax_payable_l1"] == 12.34
    # No special-invoice source for this actual small-scale period = genuine zero,
    # while the first declaration has no predecessor (a genuine null).
    assert actual["vat"][0]["output_tax_special_l1"] == 0
    assert actual["vat"][0]["supersedes_id"] is None
    assert actual["vat"][1]["supersedes_id"] == vat_id

    other = _new(client, "typed-tax-cross")
    for kind in types:
        response = _scoped(client, "GET", path, other, params={"period": period, "tax_type": kind})
        assert _same_json(response, seen[-1]) == []
    original_account = next(row for row in client.get("/api/accounts").json() if row["id"] == get_account_id())
    mismatch = _scoped(client, "GET", path, {**other, "ledger_uid": original_account["ledger_uid"]},
                       params={"period": period, "tax_type": "vat"})
    assert mismatch.status_code == 409, mismatch.text

    adapter = TypeAdapter(TaxDeclarationVersionListOut)
    with pytest.raises(ValidationError):
        adapter.validate_python([actual_raw["vat"][0], actual_raw["surcharge"][0]])
    with pytest.raises(ValidationError):
        adapter.validate_python([{**actual_raw["vat"][0], "revision_request_digest": "private"}])


def test_tax_versions_openapi_exact_orm_fields_and_no_private_digest(client):
    models = tax_declaration_versions.DECLARATION_MODELS
    outputs = {"vat": VATDeclarationVersionOut, "surcharge": SurchargeDeclarationVersionOut,
               "income_tax": IncomeTaxDeclarationVersionOut}
    document = client.get("/openapi.json").json()
    definitions = document["components"]["schemas"]
    endpoint = document["paths"]["/api/tax/declaration-versions"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert len(endpoint["anyOf"]) == 3
    for kind, model in models.items():
        expected = {column.name for column in model.__table__.columns} - {"revision_request_digest"}
        assert set(outputs[kind].model_fields) == expected
        schema = definitions[outputs[kind].__name__]
        assert set(schema["properties"]) == set(schema["required"]) == expected
        assert schema["additionalProperties"] is False
    inventory = document["paths"]["/api/inventory/{product_id}/adjustments/{adj_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert inventory["$ref"].endswith("/InventoryAdjustmentReadOut")

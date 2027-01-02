"""Actual source responses for shared list consumers and directly called tax guidance."""
from decimal import Decimal
from uuid import uuid4

import pytest

from helpers import get_account_id
from test_support.auth import ensure_test_user, TEST_ADMIN_USERNAME, TEST_ADMIN_PASSWORD
from tests.integration.test_invoice_to_sale_order import (
    _base_out_invoice_payload, _business_rows, _h, _post,
)

pytestmark = pytest.mark.integration


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def test_referenced_lists_and_direct_tax_guide_read_actual_nonempty_contract(client, db, fresh_tables):
    payload = _base_out_invoice_payload(client)
    payload["invoice_type"] = "special"
    created = _ok(_post(client, payload))
    sale_id = created["data"]["related_order_id"]
    _ok(client.post("/api/expenses", headers=_h(), json={
        "category": "办公用品", "functional_category": "管理费用", "amount": "100.00",
        "expense_date": "2026-06-17", "payment_method": "company", "payment_status": "unpaid",
        "description": "真实合成费用", "idempotency_key": uuid4().hex,
    }))
    other = _ok(client.post("/api/accounts",headers=_h(),json={
        "name":"合成空白公司","code":"blind-empty-company","type":"company",
        "taxpayer_type":"small_scale","urban_tax_rate_tier":"city"}))
    aid = get_account_id()
    assert other["id"] != aid
    ensure_test_user(db, account_id=aid, username=TEST_ADMIN_USERNAME, password=TEST_ADMIN_PASSWORD)
    admin = _ok(client.post("/api/auth/login", json={
        "username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD}))
    ensure_test_user(db,account_id=aid,username="blind-read-member",
                     password="synthetic-test-pass-1",role="user")
    member = _ok(client.post("/api/auth/login",json={
        "username":"blind-read-member","password":"synthetic-test-pass-1"}))
    before = _business_rows(db)
    results = {}
    for domain in ("customers", "suppliers", "purchases", "sales", "expenses"):
        body = _ok(client.get(f"/api/{domain}", headers=_h(), params={"page": 1, "page_size": 20}))
        assert isinstance(body["total"], int) and body["total"] > 0
        assert isinstance(body["items"], list) and len(body["items"]) == body["total"]
        assert len({row["id"] for row in body["items"]}) == len(body["items"])
        for row in body["items"]:
            assert type(row["id"]) is int and row["id"] > 0
        empty = _ok(client.get(f"/api/{domain}", headers=_h(), params={"page": body["total"] + 1, "page_size": 20}))
        assert empty["items"] == [] and empty["total"] == body["total"]
        foreign = _ok(client.get(f"/api/{domain}",headers=_h(other["id"]),
                                 params={"page":1,"page_size":20}))
        assert foreign["items"] == [] and foreign["total"] == 0
        results[domain] = body
    for domain in ("customers", "suppliers"):
        assert {"name","contact","phone","address","notes"} <= results[domain]["items"][0].keys()
    for domain in ("sales", "purchases"):
        assert {"order_no","items","total_price","business_date","status"} <= results[domain]["items"][0].keys()
        assert Decimal(str(results[domain]["summary"]["total_price"])) > 0
    assert results["sales"]["items"][0]["id"] == sale_id
    assert {"amount","category","expense_date"} <= results["expenses"]["items"][0].keys()
    assert Decimal(str(results["expenses"]["items"][0]["amount"])) == Decimal("100")
    income = _ok(client.get("/api/financial-reports/income-statement", headers=_h(),
                            params={"start_date":"2026-01-01", "end_date":"2026-06-30"}))
    assert Decimal(str(income["revenue"])) == Decimal("1000")
    assert Decimal(str(income["cost_of_goods_sold"])) == Decimal("500")
    for field in ("total_operating_expenses", "gross_profit_total"):
        assert income[field] is not None
        Decimal(str(income[field]))
    monthly = _ok(client.get("/api/tax-report/monthly", headers=_h(), params={"year":2026,"month":6}))
    assert Decimal(str(monthly["output_total"])) == Decimal("1000")
    assert Decimal(str(monthly["output_tax_l1"])) == Decimal("30")
    assert Decimal(str(monthly["input_tax_l1"])) == Decimal("0")
    assert len(monthly["invoice_list"]) == 1 and monthly["invoice_list"][0]["invoice_no"] == payload["invoice_no"]
    assert {"direction","certification_status","id","invoice_no","counterparty_name","tax_amount"} <= monthly["invoice_list"][0].keys()
    users = _ok(client.get("/api/auth/users",headers={"Authorization":f"Bearer {admin['access_token']}"}))
    assert isinstance(users["users"],list) and users["users"]
    assert all({"id","username","role"} <= row.keys() for row in users["users"])
    assert TEST_ADMIN_USERNAME in {row["username"] for row in users["users"]}
    rejected=client.get("/api/auth/users",headers={"Authorization":f"Bearer {member['access_token']}"})
    assert rejected.status_code == 403 and rejected.json()["error"]["code"] == "AUTH_USER_MANAGE_FORBIDDEN"
    assert "users" not in rejected.json()
    assert _business_rows(db) == before


def test_inline_bank_creation_update_and_personal_receipt_readback(client,db,fresh_tables):
    bank=_ok(client.post("/api/bank-accounts",headers=_h(),json={
        "bank_name":"合成银行","account_number":"SYNTH-000","balance":0,"description":"原备注"}))
    bank_id=bank["id"]
    _ok(client.put(f"/api/bank-accounts/{bank_id}",headers=_h(),json={"description":"真实新备注"}))
    actual=_ok(client.get("/api/bank-accounts",headers=_h()))
    assert len(actual["items"]) == 1 and actual["items"][0]["id"] == bank_id
    assert actual["items"][0]["description"] == "真实新备注"
    assert Decimal(str(actual["items"][0]["balance"])) == Decimal(0)
    personal=_ok(client.post("/api/accounts",headers=_h(),json={
        "name":"合成个人账","code":"synthetic-personal","type":"personal",
        "taxpayer_type":"small_scale","urban_tax_rate_tier":"city"}))
    personal_id=personal["id"]
    txn=_ok(client.post("/api/personal",headers=_h(personal_id),json={
        "type":"expense","amount":"12.30","category":"餐饮","date":"2026-06-18",
        "description":"真实合成个人"}))
    assert type(txn["id"]) is int and txn["id"] > 0
    rows=_ok(client.get("/api/personal",headers=_h(personal_id)))["items"]
    assert len(rows)==1 and rows[0]["id"]==txn["id"] and Decimal(str(rows[0]["amount"])) == Decimal("12.30")

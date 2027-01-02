"""Targeted group-1 contracts. Evidence only: never alter the unresolved-call gate.

These assertions pin keys consumed by actual components against live OpenAPI and
check a deliberately removed field from that same schema. Deep dynamic dictionaries
are not treated as typed response objects. The normal scanner remains authoritative
for discovering any further frontend reads.
"""
from copy import deepcopy
import re

import pytest

from tests.unit.test_api_response_keys import _frontend_calls

DESCRIPTOR = ("id", "image_url", "mime_type", "filename")
PAGE = ("items", "total", "items.*.id")
MASTER_PAGE = (*PAGE, "items.*.name")
BANK_PAGE = (*PAGE, "items.*.bank_name", "items.*.account_number")
MEMBERS = ("*.user_id", "*.username", "*.role", "*.created_at")
USERS = tuple("users.*." + key for key in ("id", "username", "role", "is_active"))
ATTACHMENT_LIST = ("items", "legacy_pending", *("items.*." + key for key in DESCRIPTOR))
BANK_TRANSACTIONS = (*PAGE, *("items.*." + key for key in (
    "account_id", "related_entity_type", "related_entity_id", "bank_account_id",
    "transaction_type", "is_reversed", "source_authority.voucher_id", "amount", "transaction_date",
)))
INCOME_REPORT = ("tax_amount", "tax_rate", "small_micro_unconfirmed", "reduction_item",
                 "total_revenue_l1", "total_cost", "gross_profit", "operating_expenses", "taxable_income")
INVENTORY_DETAIL = ("found", *("original_receipt." + key for key in (
    "product_id", "adjustment_id", "stock_move_id", "transition_voucher_id", "delta",
    "adjust_date", "target_quantity", "amount", "direction",
)), *("current." + key for key in (
    "reversed", "approval_voucher_id", "quantity", "total_value", "average_cost", "approval_date",
)))
ACCOUNT_LIST = tuple("*." + key for key in (
    "id", "name", "ledger_uid", "lifecycle_revision", "membership_generation",
    "lifecycle_state", "taxpayer_type", "type",
))
# These two are deliberately partial: report/facts/result and blocker items
# are dictionaries with no declared child fields; no claim of full typed coverage.
TEMPLATE_PARTIAL = ("ready", "report", "template.filename", "template.sheets",
                    "gate.blockers", "fingerprint")
INTAKE_PARTIAL = ("intake_id", "status", "revision", "facts", "history",
                  "missing_fields", "field_labels", "preview_token", "preview", "result", "last_error")

CASES = [
    ("AccountMembersPanel.vue#reload#listAccountMembers", "GET", "/api/accounts/{}/members", MEMBERS),
    ("AccountMembersPanel.vue#reload#listMembershipCandidates", "GET", "/api/auth/users", USERS),
    ("Layout.vue#loadAccounts#getAccounts", "GET", "/api/accounts", ACCOUNT_LIST),
    ("CWBBXQYKJZZ.vue#previewTemplate#previewCWBBTemplate", "POST", "/api/export/cwbb-xqykjzz/preview", TEMPLATE_PARTIAL),
    ("DraftAttachmentPicker.vue#upload#uploadImage", "POST", "/api/upload/image", DESCRIPTOR),
    ("DraftAttachmentPicker.vue#reload#listImages", "GET", "/api/attachments/images", ATTACHMENT_LIST),
    ("FixedAssetsTab.vue#confirmDispose#getBankTransactions", "GET", "/api/bank-transactions", BANK_TRANSACTIONS),
    ("FixedAssetsTab.vue#confirmDispose#getFixedAssets", "GET", "/api/fixed-assets", (*PAGE, "items.*.account_id")),
    ("FixedAssetsTab.vue#showDispose#getBankAccounts", "GET", "/api/bank-accounts", BANK_PAGE),
    ("ImageUpload.vue#handleUpload#uploadImage", "POST", "/api/upload/image", DESCRIPTOR),
    ("ImageUpload.vue#reload#listImages", "GET", "/api/attachments/images", ATTACHMENT_LIST),
    ("IncomeTaxReportSection.vue#request#getIncomeTaxReport", "GET", "/api/income-tax-report", INCOME_REPORT),
    ("IntakeBusiness.vue#readIntakeBusiness#getBusiness", "GET", "/api/intakes/{}/business", INTAKE_PARTIAL),
    ("IntakeBusiness.vue#load#getCustomers", "GET", "/api/customers", MASTER_PAGE),
    ("IntakeBusiness.vue#load#getProducts", "GET", "/api/products", MASTER_PAGE),
    ("IntakeBusiness.vue#load#getSuppliers", "GET", "/api/suppliers", MASTER_PAGE),
    ("InventoryAdjustmentDialog.vue#readDetail#readAdjustment", "GET", "/api/inventory/{}/adjustments/{}", INVENTORY_DETAIL),
    ("Layout.vue#loadAccounts#getAccounts", "GET", "/api/accounts", ACCOUNT_LIST),
]


def _normalized(path):
    return re.sub(r"\{[^}]+\}", "{}", path)


def _response_schema(document, method, path):
    selected, = [name for name in document["paths"] if _normalized(name) == path]
    response = document["paths"][selected][method.lower()]["responses"]["200"]
    return response["content"]["application/json"]["schema"]


def _object_shape(document, schema):
    """Resolve actual refs and nullable wrappers; no permissive union merge."""
    if "$ref" in schema:
        reference = schema["$ref"]
        assert reference.startswith("#/components/schemas/")
        return _object_shape(document, document["components"]["schemas"][reference.rsplit("/", 1)[1]])
    if "anyOf" in schema:
        members = [item for item in schema["anyOf"] if item.get("type") != "null"]
        if len(members) == 1:
            return _object_shape(document, members[0])
    return schema


def _schema_at(document, schema, path):
    for segment in path.split("."):
        schema = _object_shape(document, schema)
        if segment == "*":
            assert schema.get("type") == "array" and "items" in schema, path
            schema = schema["items"]
        else:
            assert segment in schema.get("properties", {}), path
            schema = schema["properties"][segment]
    return schema


def _remove_actual_leaf(document, schema, path):
    parts = path.split(".")
    parent = _schema_at(document, schema, ".".join(parts[:-1])) if len(parts) > 1 else schema
    parent = _object_shape(document, parent)
    parent["properties"].pop(parts[-1])
    if parts[-1] in parent.get("required", []):
        parent["required"].remove(parts[-1])


def test_real_typed_response_fields_and_actual_schema_mutations(client):
    response = client.get("/openapi.json")
    assert response.status_code == 200
    document = response.json()
    calls, _ = _frontend_calls()
    actual_calls = {(call[5], call[3], call[4]) for call in calls}
    for site, method, route, fields in CASES:
        full_site = f"frontend/src/components/{site}"
        assert (full_site, method, route) in actual_calls, full_site
        schema = _response_schema(document, method, route)
        for key in fields:
            try:
                _schema_at(document, schema, key)
            except AssertionError as error:
                pytest.fail(f"{full_site} -> {method} {route}: missing typed field {key}: {error}")
        # Select the most deeply consumed field in the actual declared shape.
        # Removing that field from the real schema must fail this site contract.
        victim = max(fields, key=lambda field: (field.count("."), field))
        changed = deepcopy(document)
        broken = _response_schema(changed, method, route)
        _remove_actual_leaf(changed, broken, victim)
        with pytest.raises(AssertionError, match=re.escape(victim)):
            _schema_at(changed, broken, victim)


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()




def test_real_members_candidates_and_accounts(client, db):
    from test_support.auth import ensure_test_user, test_auth_headers
    from tests.integration.test_ledger_identity import _default, _new, _scoped, _headers

    a = _default(client)
    b = _new(client, "合成候选权限乙账")
    member = ensure_test_user(db, account_id=a["id"], username="synthetic-contract-member",
                              role="user", password="synthetic-only-member-pass")
    candidate = ensure_test_user(db, account_id=b["id"], username="synthetic-contract-candidate",
                                 role="user", password="synthetic-only-candidate-pass")
    members = _ok(_scoped(client, "GET", f"/api/accounts/{a['id']}/members", a))
    member_row = next(row for row in members if row["user_id"] == member.id)
    assert member_row["username"] == member.username and member_row["role"] == "user"
    assert "created_at" in member_row
    admin_auth = test_auth_headers(db=db)
    users = _ok(client.get("/api/auth/users", headers=admin_auth))
    user = next(row for row in users["users"] if row["id"] == candidate.id)
    assert user["role"] == "user" and user["is_active"] is True and user["username"] == candidate.username
    assert not any(row["user_id"] == candidate.id for row in members)
    accounts = _ok(client.get("/api/accounts"))
    actual_a = next(row for row in accounts if row["id"] == a["id"])
    assert (actual_a["ledger_uid"], actual_a["lifecycle_state"], actual_a["lifecycle_revision"]) == (
        a["ledger_uid"], "active", a["lifecycle_revision"])
    member_auth = test_auth_headers(db=db, username=member.username)
    denied = client.request("GET", f"/api/accounts/{a['id']}/members", headers={
        **_headers(a), **member_auth}, bind_ledger=False)
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "ADMIN_REQUIRED", denied.text
    denied = client.get("/api/auth/users", headers=member_auth)
    assert denied.status_code == 403, denied.text


def test_real_bound_and_private_attachment_descriptors(client, db):
    from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot
    from tests.integration.test_t1_attachment_authority import _PNG, _expense

    a = _new(client, "合成图片甲账")
    b = _new(client, "合成图片乙账")
    eid = _expense(client, a)
    for kind, record_id in (("bound", eid), ("draft", 0)):
        params = {"business_type": "expense", "record_id": record_id}
        expected = _ok(_scoped(client, "POST", "/api/upload/image", a, data=params,
                               files={"file": (kind + ".png", _PNG, "image/png")}))
        assert set(expected) == set(DESCRIPTOR)
        assert expected["image_url"] == "/api/attachments/images/" + expected["id"]
        assert expected["filename"] == kind + ".png" and expected["mime_type"] == "image/png"
        db.rollback()
        before = _physical_snapshot(db.get_bind())
        data = _ok(_scoped(client, "GET", "/api/attachments/images", a, params=params))
        db.rollback()
        assert _physical_snapshot(db.get_bind()) == before
        assert data == {"items": [expected], "legacy_pending": False}
        denied = _scoped(client, "GET", expected["image_url"], b)
        assert denied.status_code == 404 and expected["id"] not in denied.text


def test_real_positive_asset_disposal_readback(client, db):
    from tests.integration.test_fixed_asset_disposal_readback_contract import (
        _asset, _bank, _dispose, _verify_original,
    )
    from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot

    a = _new(client, "合成资产处置甲账")
    bank_id = _bank(client, a, "group1")
    aid = _asset(client, a, "group1")
    banks = _ok(_scoped(client, "GET", "/api/bank-accounts", a))
    assert banks["total"] == len(banks["items"]) == 1
    bank = banks["items"][0]
    assert bank["id"] == bank_id and bank["account_id"] == a["id"]
    assert bank["bank_name"] and bank["account_number"]
    receipt = _dispose(client, a, aid, bank_id)
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    tx = _verify_original(client, a, aid, bank_id, receipt)
    assert tx["source_authority"]["voucher_id"] == receipt["voucher_id"]
    assets = _ok(_scoped(client, "GET", "/api/fixed-assets", a, params={
        "status": "报废", "page": 1, "page_size": 1000}))
    transactions = _ok(_scoped(client, "GET", "/api/bank-transactions", a, params={
        "bank_account_id": bank_id, "page": 1, "page_size": 1000}))
    assert assets["total"] == len(assets["items"]) and transactions["total"] == len(transactions["items"])
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before


def test_real_stocktake_receipt_current_and_invalid_identity(client, db):
    from tests.integration.test_inventory_adjustment_account_classification import _stock, _adjust
    from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot
    from helpers import headers

    _, pid, _, _, _, _ = _stock(client, db, "materials")
    result = _ok(_adjust(client, pid, target=1, unit_cost=None))
    adj_id = result["adjustment_id"]
    path = f"/api/inventory/{pid}/adjustments/{adj_id}"
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    payload = _ok(client.get(path, headers=headers()))
    assert payload["found"] is True
    assert payload["original_receipt"]["product_id"] == pid
    assert payload["original_receipt"]["adjustment_id"] == adj_id
    assert payload["original_receipt"]["transition_voucher_id"] > 0
    assert int(payload["current"]["quantity"]) == 1 and payload["current"]["reversed"] is False
    assert payload["current"]["approval_voucher_id"] is None
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    other = _new(client, "合成盘点权限乙账")
    rejected = _scoped(client, "GET", path, other)
    assert rejected.status_code in (404, 422) and "original_receipt" not in rejected.json()


def test_real_intake_pages_and_tax_receipt(client, db):
    from factories import api_create_product, api_create_supplier, api_create_customer
    from helpers import headers, get_account_id
    from tests.integration.test_voucher_taxpayer_identity import _create_intake
    from tests.integration.test_income_tax_history_snapshot import _declare

    hid = headers()
    product, _ = api_create_product(client, hid)
    supplier, _ = api_create_supplier(client, hid)
    customer, _ = api_create_customer(client, hid)
    pages = {}
    for route, identity in (("products", product), ("suppliers", supplier), ("customers", customer)):
        data = _ok(client.get(f"/api/{route}", headers=hid, params={"page": 1, "page_size": 1000}))
        assert data["total"] == len(data["items"])
        row = next(row for row in data["items"] if row["id"] == identity)
        assert row["name"]
        pages[route] = data
    intake = _create_intake(client, direction="in", invoice_type="ordinary",
                            counterparty="合成事实甲", issue_date="2026-06-10",
                            amount_with_tax="101.00", tax_amount="1.00", tax_rate="0.01")
    facts = _ok(client.get(f"/api/intakes/{intake}/business", headers=hid))
    assert facts["intake_id"] == intake and isinstance(facts["facts"], dict)
    assert facts["status"] == "draft" and isinstance(facts["missing_fields"], list)
    report = _ok(client.get("/api/income-tax-report", headers=hid,
                            params={"year": 2026, "quarter": 1}))
    assert report["account_id"] == get_account_id()
    assert all(key in report for key in INCOME_REPORT)
    saved = _ok(_declare(client, period="2026-Q1", declared_at="2026-04-15T00:00:00"))
    assert saved["ok"] is True
    identifier = saved["data"]["id"]
    assert type(identifier) is int and identifier > 0
    versions = _ok(client.get("/api/tax/declaration-versions", headers=hid,
                             params={"tax_type": "income_tax", "period": "2026-Q1"}))
    stored, = [row for row in versions if row["id"] == identifier]
    assert stored["account_id"] == get_account_id() and stored["period"] == "2026-Q1"
    assert stored["is_current"] is True and str(stored["actual_tax_payable_l1"]) == "87.84"


def test_dynamic_report_template_and_todo_readback(client, db):
    """Real runtime contracts where the declared OpenAPI shape is still incomplete."""
    from decimal import Decimal

    from factories import api_create_customer, api_create_product, api_create_sale
    from helpers import headers
    from tests.fixtures.report_xls_template import build_template
    from tests.integration.test_intake_business import create_intake
    from tests.integration.test_ledger_identity import _physical_snapshot

    hid = headers()
    customer, _ = api_create_customer(client, hid, name="合成报表客户")
    product, _ = api_create_product(client, hid, name="合成报表服务", track_inventory=False)
    api_create_sale(client, hid, product, customer, unit_price="100.00", tax_rate=0.03,
                    business_date="2026-06-19", partner_id=customer, counterparty_name="合成报表客户")
    intake_id = create_intake(client, "合成待办缺事实.pdf")
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    selection = {"report_type": "monthly", "date": "2026-06-30"}
    route = "/api/financial-reports/cwbb-xqykjzz"
    report = _ok(client.get(route, headers=hid, params={**selection, "reconcile": True}))
    assert (report["report_type"], report["period_start"], report["period_end"]) == (
        "monthly", "2026-06-01", "2026-06-30")
    assert report["prepared_fingerprint"]
    for key in ("balance_sheet", "income_statement", "cash_flow_statement"):
        assert report[key] and all("line_no" in row and "name" in row for row in report[key])
    revenue = next(row for row in report["income_statement"] if row["line_no"] == 1)
    assert Decimal(str(revenue["period_amount"])) > 0
    assert report["_reconciliation"]["balance_sheet"]["start"]["summary"]["status"] == "unverified"
    wrong = client.get(route, headers=hid, params={**selection, "report_type": "weekly"})
    assert wrong.status_code == 422 and "_reconciliation" not in wrong.json()

    template = _ok(client.post("/api/export/cwbb-xqykjzz/preview", headers=hid, data=selection,
                               files={"template": ("合成模板.xls", build_template())}))
    assert template["report"]["period_start"] == report["period_start"]
    assert template["report"]["income_statement"] == report["income_statement"]
    assert template["template"]["filename"] == "合成模板.xls"
    assert template["template"]["sheets"] and template["fingerprint"]
    assert isinstance(template["ready"], bool)
    assert isinstance(template["gate"]["blockers"], list)
    assert template["ready"] is False
    assert template["gate"]["blockers"]

    todos = _ok(client.get("/api/business-todos", headers=hid, params={"as_of": "2026-10-24"}))
    assert todos["active_count"] == sum(row["status"] != "deferred" for row in todos["items"])
    task, = [row for row in todos["items"] if row["key"] == f"intake:{intake_id}"]
    assert task["kind"] == "missing_facts" and task["status"] == "pending_confirmation"
    assert task["title"] and task["reason"] and task["fingerprint"]
    assert task["deadline"]["status"] == "unverified" and task["deadline"]["overdue"] is None
    assert isinstance(task["source"], dict) and task["decision_history"] == []
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

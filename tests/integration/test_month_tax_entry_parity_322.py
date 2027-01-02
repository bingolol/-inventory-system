"""#322 月结与税务：真实授权 HTTP / SDK MCP 契约、原次回执和版本边界。"""
from decimal import Decimal

import pytest

import models
from account_codes import CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE
from errors import ErrorCode
from factories import api_create_product, api_create_supplier
from helpers import get_entity_id, make_headers, uniq
from mcp_server import tools
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, AccountPeriod,
    LedgerAccountBalance, VATDeclaration, IncomeTaxDeclaration, SurchargeDeclaration,
)
from services.accounting_periods import get_ledger
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401
from tests.integration.test_mcp_protocol_layer import mcp, approve_card, _call, _payload  # noqa: F401
from tests.integration.test_tax_declaration_revision_sources import _surcharge_credit

HEADERS = make_headers(operator="user")
PERIOD = "2026-Q2"


@pytest.fixture(autouse=True)
def _clean_db(mcp):
    """每个独立合成账通过实际HTTP登录MCP宿主，选择已发现永久UID的账套。"""
    yield


def _state(db):
    """Physical business facts, including credentials' actual selected book results.

    Audit/confirmation logistics are not financial effects; no synthetic accounting
    writes may occur in preview, blocked intent, or a proven replay.
    """
    db.expire_all()
    return tuple(tuple(db.execute(model.__table__.select().order_by(*model.__table__.primary_key.columns)).all())
                 for model in (VATDeclaration, IncomeTaxDeclaration, SurchargeDeclaration,
                               AccountMove, AccountMoveLine, AccountPartialReconcile, AccountPeriod,
                               LedgerAccountBalance, models.Expense, models.Payment, models.BankTransaction,
                               models.Inventory, models.StockMove, models.ProjectCostEntry))


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _protocol(name, payload):
    # HTTP fixture depicts explicit user confirmation. The actual MCP SDK request
    # must not inherit that convenience; approved writes below use the real card.
    from commands import confirmation
    token = confirmation._auto_confirm.set(False)
    try:
        result = _call(name, dict(payload))
    finally:
        confirmation._auto_confirm.reset(token)
    return result, _payload(result)


def _mcp_error(name, payload):
    result, body = _protocol(name, payload)
    assert result.isError and body["ok"] is False, body
    return body["error"]


def _mcp_ok(name, payload):
    result, body = _protocol(name, payload)
    assert not result.isError and body["ok"] is True, body
    assert body.get("status") != "pending_confirmation", body
    return body


def _mcp_approved(name, payload, db, approve_card):
    before = _state(db)
    result, body = _protocol(name, payload)
    assert not result.isError and body["ok"] is True, body
    assert body["status"] == "pending_confirmation", body
    assert _state(db) == before, "待批准不是已过账"
    assert approve_card(body["confirm_token"])
    return _mcp_ok(name, {**payload, "confirm_token": body["confirm_token"]})


def _post(client, url, payload):
    return client.post(url, headers=HEADERS, json=payload)


def _vat_original(client, amount="0.00"):
    created = _post(client, "/api/tax/declare", {
        "period": PERIOD, "taxpayer_type": "small_scale", "declared_vat_l1": amount,
        "declared_at": "2026-07-09T00:00:00", "source_evidence": "合成首次VAT申报查询页",
    })
    assert created.status_code == 200, created.text
    return created.json()["data"]["id"]


def test_month_end_schema_exposes_force_and_matches_http_defaults():
    template = next(item for item in tools.TOOL_TEMPLATES if item["name"] == "month_end_close")
    schema = template["inputSchema"]
    assert "force" in schema["properties"]
    assert schema["properties"]["force"]["default"] is False
    assert schema["properties"]["require_confirm"]["default"] is False
    assert schema["required"] == ["period"]


def test_month_end_rejects_invalid_month_before_preview(client, db):
    before = _state(db)
    error = _mcp_error("month_end_close", {"period": "2026-13", "dry_run": True})
    http = _post(client, "/api/finance/month-close", {"period": "2026-13"})
    assert http.status_code == 422, http.text
    assert error["code"] == _error(http)["code"] == ErrorCode.VALIDATION_ERROR.value
    assert "YYYY-MM" in error["message"]
    assert _state(db) == before


def test_month_end_repeat_is_idempotent_for_both_entries(client, db):
    payload = {"category": "办公用品", "functional_category": "管理费用",
               "amount": "10.00", "expense_date": "2026-05-10", "payment_method": "company",
               "description": "合成月结幂等对照损益", "request_id": uniq("CLOSE")}
    seeded = _post(client, "/api/expenses", payload)
    assert seeded.status_code == 200, seeded.text
    ledger = get_ledger(db, 1)
    assert not db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type="period_close").count()
    arguments = {"period": "2026-05", "require_confirm": False}
    http_response = _post(client, "/api/finance/month-close", arguments)
    assert http_response.status_code == 200, http_response.text
    assert http_response.json()["status"] == "ok"
    db.expire_all()
    close_moves = db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type="period_close", is_reversal=False).all()
    assert len(close_moves) >= 1, "必须先真实产生损益结转，幂等断言才有分母"
    assert all(str(move.date_l1)[:10] == "2026-05-31" for move in close_moves)
    period = db.query(AccountPeriod).filter_by(ledger_id=ledger.id, name="2026-05").one()
    assert period.state == "closed" and period.profit_closed
    original_period_id = period.id
    before = _state(db)
    mcp_result = _mcp_ok("month_end_close", arguments)
    assert mcp_result["result"]["idempotent_replay"] is True
    assert mcp_result["result"]["account_period_id"] == original_period_id
    repeated_http = _post(client, "/api/finance/month-close", arguments)
    assert repeated_http.status_code == 200, repeated_http.text
    assert repeated_http.json()["idempotent_replay"] is True
    assert repeated_http.json()["account_period_id"] == original_period_id
    assert _state(db) == before
    # 新事实仍受已过原日期保护；force不能在无完整原券/用户原因时变成暗中重结。
    new_expense = {**payload, "request_id": uniq("CLOSE-BLOCK"), "description": "合成已关期不许新增"}
    denied_http = _post(client, "/api/expenses", new_expense)
    assert denied_http.status_code == 409, denied_http.text
    assert _error(denied_http)["code"] == ErrorCode.PERIOD_CLOSED.value
    denied_mcp = _mcp_error("create_expense", new_expense)
    assert denied_mcp["code"] == ErrorCode.PERIOD_CLOSED.value
    force = {**arguments, "force": True}
    denied_http_force = _post(client, "/api/finance/month-close", force)
    assert denied_http_force.status_code == 422, denied_http_force.text
    assert _mcp_error("month_end_close", force)["code"] == _error(denied_http_force)["code"] == ErrorCode.VALIDATION_ERROR.value
    assert _state(db) == before


def test_month_end_dry_run_respects_require_confirm(client, db):
    # Real two classified material purchases (587 + 1500), then their issue to
    # an unclosed project. Opening stock alone cannot prove a purchase's 1403/1405 purpose.
    p1, _ = api_create_product(client, HEADERS)
    p2, _ = api_create_product(client, HEADERS)
    supplier_id, _ = api_create_supplier(client, HEADERS, name="合成项目材料供应商")
    for product, amount in ((p1, "587.00"), (p2, "1500.00")):
        purchased = _post(client, "/api/invoices/quick", {
            "invoice_no": uniq("PROJ-PURCHASE"), "direction": "in", "invoice_type": "ordinary",
            "certification_status": "n_a", "is_red_invoice": False,
            "amount_with_tax": amount, "tax_amount": "0", "tax_rate": "0",
            "counterparty_name": "合成项目材料供应商", "seller_name": "合成项目材料供应商", "buyer_name": "本公司",
            "issue_date": "2026-06-10", "business_date": "2026-06-10", "purchase_order_action": "auto_create",
            "purpose": "materials", "payment_method": "company", "partner_id": supplier_id,
            "items": [{"product_id": product, "quantity": 1, "unit_price": amount, "tax_rate": "0"}],
        })
        assert purchased.status_code == 200, purchased.text
    project = _post(client, "/api/projects", {"name": "合成未结转项目-2087", "status": "active"})
    assert project.status_code == 200, project.text
    project_id = get_entity_id(project.json())
    for product, amount in ((p1, "587.00"), (p2, "1500.00")):
        issue = _post(client, "/api/projects/issues", {"project_id": project_id, "product_id": product,
                    "quantity": 1, "issue_date": "2026-06-20", "idempotency_key": uniq("PROJ-ISSUE")})
        assert issue.status_code == 200, issue.text
        assert Decimal(str(issue.json()["data"]["amount"])) == Decimal(amount)
    before = _state(db)
    blocked = _mcp_ok("month_end_close", {"period": "2026-06", "require_confirm": True, "dry_run": True})
    allowed = _mcp_ok("month_end_close", {"period": "2026-06", "require_confirm": False, "dry_run": True})
    assert blocked["preview"]["can_close"] is False
    assert allowed["preview"]["can_close"] is True, allowed
    assert allowed["preview"]["unclosed_projects"] is not None
    for info in (blocked["preview"], allowed["preview"]):
        assert Decimal(str(info["unclosed_projects"]["total_unclosed"])) == Decimal("2087.00")
        assert Decimal(str(info["unclosed_projects"]["production_cost_balance"])) == Decimal("2087.00")
    http_preview = client.get("/api/finance/month-close/preview", params={"period": "2026-06"}, headers=HEADERS)
    assert http_preview.status_code == 200, http_preview.text
    assert http_preview.json()["can_close"] is False
    http = _post(client, "/api/finance/month-close", {"period": "2026-06", "require_confirm": True})
    assert http.status_code == 409, http.text
    assert _error(http)["code"] == ErrorCode.MONTH_END_CONFIRM_REQUIRED.value
    assert _mcp_error("month_end_close", {"period": "2026-06", "require_confirm": True})["code"] == ErrorCode.MONTH_END_CONFIRM_REQUIRED.value
    assert _state(db) == before


def test_surcharge_required_amounts_are_shared(client, db):
    before = _state(db)
    http_response = _post(client, "/api/tax/surcharge-declaration", {"period": PERIOD})
    mcp_error = _mcp_error("declare_surcharge", {"period": PERIOD})
    assert http_response.status_code == 422, http_response.text
    assert _error(http_response)["code"] == mcp_error["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value
    assert _error(http_response)["data"]["field"] == mcp_error["data"]["field"]
    assert _state(db) == before


def test_income_tax_special_business_prepaid_is_required(client, db):
    before = _state(db)
    http_response = _post(client, "/api/tax/income-tax-declaration", {"period": PERIOD})
    mcp_error = _mcp_error("declare_income_tax", {"period": PERIOD})
    assert http_response.status_code == 422, http_response.text
    assert _error(http_response)["code"] == mcp_error["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value
    assert _error(http_response)["data"]["field"] == mcp_error["data"]["field"] == "special_business_prepaid"
    assert _state(db) == before


def test_vat_dry_run_returns_existing_snapshot_without_force(client, db):
    original_id = _vat_original(client)
    before = _state(db)
    result = _mcp_ok("declare_vat", {"period": PERIOD, "dry_run": True})
    assert result["existing_declaration"]["period"] == PERIOD
    assert result["existing_declaration"]["id"] == original_id
    assert _state(db) == before


def test_income_tax_dry_run_returns_existing_and_validates_formula(client, db):
    created = _post(client, "/api/tax/income-tax-declaration", {
        "period": PERIOD, "special_business_prepaid": 0, "actual_tax_payable": "100.00",
        "declared_prepaid_cumulative": "20.00", "tax_supplement": "80.00",
        "source_evidence": "合成所得税申报原表",
    })
    assert created.status_code == 200, created.text
    saved = created.json()["data"]["declaration"]
    before = _state(db)
    existing = _mcp_ok("declare_income_tax", {"period": PERIOD, "special_business_prepaid": 0, "dry_run": True})
    rows = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
    active = next(row for row in rows if row["period"] == PERIOD)
    assert existing["existing_declaration"]["period"] == PERIOD
    assert existing["existing_declaration"]["id"] == saved["id"] == active["id"]
    assert Decimal(str(active["actual_tax_payable_l1"])) == Decimal("100.00")
    assert Decimal(str(active["tax_supplement_l1"])) == Decimal("80.00")
    bad_payload = {"period": "2026-Q4", "special_business_prepaid": 0,
        "actual_tax_payable": "100.00", "declared_prepaid_cumulative": "20.00", "tax_supplement": "50.00"}
    invalid = _mcp_error("declare_income_tax", {**bad_payload, "dry_run": True})
    assert invalid["code"] == ErrorCode.VALIDATION_ERROR.value
    assert "官方申报字段不一致" in invalid["message"]
    http = _post(client, "/api/tax/income-tax-declaration", bad_payload)
    assert http.status_code == 422 and _error(http)["code"] == invalid["code"], http.text
    assert _state(db) == before


def test_vat_mcp_passes_declared_facts_and_force(client, db, approve_card):
    original_id = _vat_original(client)
    payload = {"period": PERIOD, "taxpayer_type": "small_scale", "declared_vat_l1": "12.34",
        "declared_at": "2026-07-10T00:00:00", "source_evidence": "合成税务局申报查询页（更正）",
        "force": True}
    before = _state(db)
    assert _mcp_error("declare_vat", payload)["code"] == ErrorCode.VALIDATION_ERROR.value
    assert _state(db) == before
    payload.update(expected_current_id=original_id, revision_reason="合成税务回执更正实际应纳")
    result = _mcp_approved("declare_vat", payload, db, approve_card)
    assert result["ok"] is True, result
    db.expire_all()
    old, new = db.query(VATDeclaration).filter_by(account_id=1, period=PERIOD).order_by(VATDeclaration.id).all()
    assert old.id == original_id and not old.is_current and old.declared_vat_l1 == Decimal("0.00")
    assert new.is_current and new.supersedes_id == old.id and new.id != old.id
    rows = client.get("/api/tax/declarations", headers=HEADERS).json()
    row = next(item for item in rows if item["id"] == new.id)
    assert Decimal(str(row["declared_vat_l1"])) == Decimal("12.34")
    assert row["vat_declared_at"] == "2026-07-10T00:00:00"
    assert row["vat_source_evidence"] == payload["source_evidence"]
    after = _state(db)
    replay = _mcp_ok("declare_vat", payload)
    assert replay["result"]["id"] == new.id
    assert _state(db) == after


def test_surcharge_duplicate_updates_instead_of_mcp_only_rejection(client, db, approve_card):
    """HTTP原申报和MCP正式更正共享版本契约：不是MCP专属拒绝或同ID覆盖。"""
    vat_id = _vat_original(client, "100.00")
    first = _post(client, "/api/tax/surcharge-declaration", {
        "period": PERIOD, "urban_construction_tax_l1": "1.00", "education_surcharge_l1": "2.00",
        "local_education_surcharge_l1": "3.00", "vat_declaration_id": vat_id,
        "declared_at": "2026-07-09T00:00:00", "source_evidence": "合成首次附加税原件"})
    assert first.status_code == 200, first.text
    first_id = first.json()["data"]["id"]
    assert _surcharge_credit(db) == {CITY_CONSTRUCTION_TAX_PAYABLE: Decimal("1"),
        EDUCATION_SURCHARGE_PAYABLE: Decimal("2"), LOCAL_EDUCATION_SURCHARGE_PAYABLE: Decimal("3")}
    payload = {"period": PERIOD, "urban_construction_tax_l1": "4.00", "education_surcharge_l1": "5.00",
               "local_education_surcharge_l1": "6.00", "declared_at": "2026-07-10T00:00:00",
               "source_evidence": "合成附加税申报查询页（更正）", "vat_declaration_id": vat_id}
    before = _state(db)
    denied = _post(client, "/api/tax/surcharge-declaration", payload)
    assert denied.status_code == 422, denied.text
    assert _mcp_error("declare_surcharge", payload)["code"] == _error(denied)["code"] == ErrorCode.VALIDATION_ERROR.value
    assert _state(db) == before
    payload.update(expected_current_id=first_id, revision_reason="合成原附加税逐项正式更正")
    result = _mcp_approved("declare_surcharge", payload, db, approve_card)
    assert result["ok"] is True, result
    db.expire_all()
    old, new = db.query(SurchargeDeclaration).filter_by(account_id=1, period=PERIOD).order_by(SurchargeDeclaration.id).all()
    assert old.id == first_id and not old.is_current and old.total_l1 == Decimal("6.00")
    assert new.id != old.id and new.supersedes_id == old.id and new.is_current
    assert old.vat_declaration_id == new.vat_declaration_id == vat_id
    rows = client.get("/api/tax/surcharge-declarations", headers=HEADERS).json()
    row = next(item for item in rows if item["id"] == new.id)
    assert Decimal(str(row["total_l1"])) == Decimal("15.00")
    assert row["declared_at"] == "2026-07-10T00:00:00"
    assert row["source_evidence"] == payload["source_evidence"]
    assert _surcharge_credit(db) == {CITY_CONSTRUCTION_TAX_PAYABLE: Decimal("4"),
        EDUCATION_SURCHARGE_PAYABLE: Decimal("5"), LOCAL_EDUCATION_SURCHARGE_PAYABLE: Decimal("6")}
    after = _state(db)
    assert _mcp_ok("declare_surcharge", payload)["result"]["id"] == new.id
    assert _state(db) == after
    # Closed period: same exact historical request is a read-only replay, but new
    # changed accounting facts cannot bypass the original date in either entry.
    closed = _post(client, "/api/finance/month-close", {"period": "2026-06", "require_confirm": False})
    assert closed.status_code == 200, closed.text
    closed_state = _state(db)
    assert _mcp_ok("declare_surcharge", payload)["result"]["id"] == new.id
    changed = {**payload, "urban_construction_tax_l1": "7.00", "expected_current_id": new.id,
               "revision_reason": "合成另一更正", "source_evidence": "合成新原件"}
    http_blocked = _post(client, "/api/tax/surcharge-declaration", changed)
    assert http_blocked.status_code == 409, http_blocked.text
    assert _mcp_error("declare_surcharge", changed)["code"] == _error(http_blocked)["code"] == ErrorCode.PERIOD_CLOSED.value
    assert _state(db) == closed_state

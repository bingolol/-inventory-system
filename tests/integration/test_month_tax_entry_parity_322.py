"""#322 月结与税务：HTTP/MCP 必须共享输入契约和重复申报行为。"""
from datetime import date
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from helpers import make_headers
from mcp_server import tools
from models_finance import AccountMove, AccountPeriod, Ledger
from tests.integration.test_month_end_unclosed_project_http import unclosed_ledger as unclosed_ledger

HEADERS = make_headers(operator="user")
PERIOD = "2026-Q2"


@pytest.fixture(autouse=True)
def _clean_db(fresh_tables):
    yield


def _bind_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": 1, "instance_id": identity["instance_id"]})


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _mcp_error(call, payload):
    with pytest.raises(BusinessError) as caught:
        call(payload)
    return caught.value


def test_month_end_schema_exposes_force_and_matches_http_defaults():
    template = next(item for item in tools.TOOL_TEMPLATES if item["name"] == "month_end_close")
    schema = template["inputSchema"]
    assert "force" in schema["properties"]
    assert schema["properties"]["force"]["default"] is False
    assert schema["properties"]["require_confirm"]["default"] is False
    assert schema["required"] == ["period"]


def test_month_end_rejects_invalid_month_before_preview():
    _bind_account()
    error = _mcp_error(tools.month_end_close, {"period": "2026-13", "dry_run": True})
    assert error.code is ErrorCode.VALIDATION_ERROR
    assert "YYYY-MM" in error.message


def test_month_end_repeat_is_idempotent_for_both_entries(client, db):
    seeded = client.post(
        "/api/expenses",
        headers=HEADERS,
        json={
            "category": "办公用品",
            "functional_category": "管理费用",
            "amount": "10.00",
            "expense_date": "2026-05-10",
            "payment_method": "company",
            "payment_status": "unpaid",
            "description": "月结幂等对照损益",
        },
    )
    assert seeded.status_code == 200, seeded.text
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    db.add(AccountPeriod(
        ledger_id=ledger.id,
        name="2026-05",
        date_start=date(2026, 5, 1),
        date_end=date(2026, 5, 31),
        state="closed",
    ))
    db.commit()
    _bind_account()

    http_response = client.post(
        "/api/finance/month-close",
        headers=HEADERS,
        json={"period": "2026-05", "require_confirm": False},
    )
    assert http_response.status_code == 200, http_response.text
    close_moves = db.query(AccountMove).filter(
        AccountMove.source_type == "period_close",
        AccountMove.is_reversal == False,
    ).count()
    assert close_moves >= 1, "必须先有真实损益结转，幂等断言才有分母"
    mcp_result = tools.month_end_close({
        "period": "2026-05",
        "require_confirm": False,
    })
    assert mcp_result["ok"] is True, mcp_result
    assert db.query(AccountMove).filter(
        AccountMove.source_type == "period_close",
        AccountMove.is_reversal == False,
    ).count() == close_moves


def test_month_end_dry_run_respects_require_confirm(client, unclosed_ledger):
    _bind_account()
    blocked = tools.month_end_close({
        "period": "2026-06", "require_confirm": True, "dry_run": True,
    })
    allowed = tools.month_end_close({
        "period": "2026-06", "require_confirm": False, "dry_run": True,
    })
    assert blocked["preview"]["can_close"] is False
    assert allowed["preview"]["can_close"] is True
    assert allowed["preview"]["unclosed_projects"] is not None


def test_surcharge_required_amounts_are_shared(client):
    _bind_account()
    http_response = client.post(
        "/api/tax/surcharge-declaration",
        headers=HEADERS,
        json={"period": PERIOD},
    )
    mcp_error = _mcp_error(tools.declare_surcharge, {"period": PERIOD})
    assert http_response.status_code == 422, http_response.text
    assert _error(http_response)["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value
    assert mcp_error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert _error(http_response)["data"]["field"] == mcp_error.data["field"]


def test_income_tax_special_business_prepaid_is_required(client):
    _bind_account()
    http_response = client.post(
        "/api/tax/income-tax-declaration",
        headers=HEADERS,
        json={"period": PERIOD},
    )
    mcp_error = _mcp_error(tools.declare_income_tax, {"period": PERIOD})
    assert http_response.status_code == 422, http_response.text
    assert _error(http_response)["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value
    assert mcp_error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert _error(http_response)["data"]["field"] == mcp_error.data["field"] == "special_business_prepaid"


def test_vat_dry_run_returns_existing_snapshot_without_force(client):
    created = client.post(
        "/api/tax/declare?force=true",
        headers=HEADERS,
        json={"period": PERIOD, "taxpayer_type": "small_scale"},
    )
    assert created.status_code == 200, created.text
    _bind_account()
    result = tools.declare_vat({"period": PERIOD, "dry_run": True})
    assert result["existing_declaration"]["period"] == PERIOD
    assert result["existing_declaration"]["id"] == created.json()["data"]["id"]


def test_income_tax_dry_run_returns_existing_and_validates_formula(client):
    created = client.post(
        "/api/tax/income-tax-declaration?force=true",
        headers=HEADERS,
        json={
            "period": PERIOD,
            "special_business_prepaid": 0,
            "actual_tax_payable": "100.00",
            "declared_prepaid_cumulative": "20.00",
            "tax_supplement": "80.00",
        },
    )
    assert created.status_code == 200, created.text
    _bind_account()
    existing = tools.declare_income_tax({
        "period": PERIOD, "special_business_prepaid": 0, "dry_run": True,
    })
    rows = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
    saved = next(row for row in rows if row["period"] == PERIOD)
    assert existing["existing_declaration"]["period"] == PERIOD
    assert existing["existing_declaration"]["id"] == saved["id"]

    invalid = _mcp_error(tools.declare_income_tax, {
        "period": "2026-Q4",
        "special_business_prepaid": 0,
        "actual_tax_payable": "100.00",
        "declared_prepaid_cumulative": "20.00",
        "tax_supplement": "50.00",
        "dry_run": True,
    })
    assert invalid.code is ErrorCode.VALIDATION_ERROR
    assert "官方申报字段不一致" in invalid.message


def test_vat_mcp_passes_declared_facts_and_force(client):
    _bind_account()
    result = tools.declare_vat({
        "period": PERIOD,
        "taxpayer_type": "small_scale",
        "declared_vat_l1": "12.34",
        "declared_at": "2026-07-10T00:00:00",
        "source_evidence": "税务局申报查询页",
        "force": True,
    })
    assert result["ok"] is True, result
    rows = client.get("/api/tax/declarations", headers=HEADERS).json()
    row = next(item for item in rows if item["period"] == PERIOD)
    assert Decimal(str(row["declared_vat_l1"])) == Decimal("12.34")
    assert row["vat_declared_at"] == "2026-07-10T00:00:00"
    assert row["vat_source_evidence"] == "税务局申报查询页"


def test_surcharge_duplicate_updates_instead_of_mcp_only_rejection(client):
    vat = client.post(
        "/api/tax/declare?force=true",
        headers=HEADERS,
        json={"period": PERIOD, "taxpayer_type": "small_scale"},
    )
    assert vat.status_code == 200, vat.text
    first = client.post(
        "/api/tax/surcharge-declaration",
        headers=HEADERS,
        json={
            "period": PERIOD,
            "urban_construction_tax_l1": "1.00",
            "education_surcharge_l1": "2.00",
            "local_education_surcharge_l1": "3.00",
        },
    )
    assert first.status_code == 200, first.text
    first_id = first.json()["data"]["id"]

    _bind_account()
    result = tools.declare_surcharge({
        "period": PERIOD,
        "urban_construction_tax_l1": "4.00",
        "education_surcharge_l1": "5.00",
        "local_education_surcharge_l1": "6.00",
        "declared_at": "2026-07-10T00:00:00",
        "source_evidence": "附加税申报查询页",
    })
    assert result["ok"] is True, result
    rows = client.get("/api/tax/surcharge-declarations", headers=HEADERS).json()
    row = next(item for item in rows if item["id"] == first_id)
    assert Decimal(str(row["total_l1"])) == Decimal("15.00")
    assert row["declared_at"] == "2026-07-10T00:00:00"
    assert row["source_evidence"] == "附加税申报查询页"

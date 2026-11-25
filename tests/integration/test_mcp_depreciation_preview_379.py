"""#379 MCP 折旧预演必须与正式引擎的资格、金额和幂等结果一致。"""
from datetime import date
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from models_finance import AccountMove
from mcp_server import tools

HEADERS = make_headers(operator="user")
PERIOD = "2026-09"


@pytest.fixture(autouse=True)
def _clean_db(fresh_tables):
    yield


def _bind_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(),
        "instance_id": identity["instance_id"],
    })


def _asset(db, code, **overrides):
    payload = {
        "account_id": 1,
        "asset_code": code,
        "name": code,
        "category": "机器设备",
        "original_value_l1": Decimal("120000.00"),
        "salvage_rate_l3": Decimal("0.05"),
        "useful_life_l3": 60,
        "depreciation_method_l3": "年限平均法",
        "start_date_l1": date(2025, 1, 1),
        "accumulated_depreciation_l4": Decimal("0"),
        "status": "在用",
    }
    payload.update(overrides)
    row = models.FixedAsset(**payload)
    db.add(row)
    db.flush()
    return row


def test_preview_matches_engine_amounts_and_eligibility(client, db):
    normal = _asset(db, "FA-PREVIEW-NORMAL")
    full = _asset(db, "FA-PREVIEW-FULL",
                  accumulated_depreciation_l4=Decimal("114000.00"))
    same_month = _asset(db, "FA-PREVIEW-SAME-MONTH",
                        start_date_l1=date(2026, 9, 1))
    future = _asset(db, "FA-PREVIEW-FUTURE",
                    start_date_l1=date(2026, 10, 1))
    retired = _asset(db, "FA-PREVIEW-RETIRED", status="报废")
    db.commit()

    _bind_account()
    result = tools.batch_depreciate({"period": PERIOD, "dry_run": True})

    rows = {row["id"]: row for row in result["preview"]["assets"]}
    assert set(rows) == {normal.id, full.id}
    assert Decimal(str(rows[normal.id]["monthly_depreciation"])) == Decimal("1900.00")
    assert Decimal(str(rows[full.id]["monthly_depreciation"])) == Decimal("0.00")
    assert result["preview"]["count"] == 1
    assert Decimal(str(result["preview"]["total"])) == Decimal("1900.00")
    assert same_month.id not in rows and future.id not in rows and retired.id not in rows

    actual = tools.batch_depreciate({"period": PERIOD})
    actual_total = sum(
        (Decimal(row["amount"]) for row in actual["result"]["details"]),
        Decimal("0"),
    )
    assert actual_total == Decimal(str(result["preview"]["total"]))
    assert normal.id in {row["asset_id"] for row in actual["result"]["details"]}


@pytest.mark.parametrize("original,salvage,life,accumulated,expected", [
    ("12000.00", "0", 12, "0", "1000.00"),
    ("12000.00", "1", 12, "0", "0.00"),
    ("12000.00", "0", 0, "0", "0.00"),
    ("12000.00", "0", 12, "11900.00", "100.00"),
])
def test_preview_uses_engine_rounding_and_cap_boundaries(
        client, db, original, salvage, life, accumulated, expected):
    asset = _asset(
        db, f"FA-BOUNDARY-{life}-{accumulated}",
        original_value_l1=Decimal(original),
        salvage_rate_l3=Decimal(salvage),
        useful_life_l3=life,
        accumulated_depreciation_l4=Decimal(accumulated),
    )
    db.commit()
    _bind_account()
    result = tools.batch_depreciate({"period": PERIOD, "dry_run": True})
    row = next(item for item in result["preview"]["assets"] if item["id"] == asset.id)
    assert Decimal(str(row["monthly_depreciation"])) == Decimal(expected)


def test_preview_reuses_existing_period_and_writes_nothing(client, db):
    asset = _asset(db, "FA-PREVIEW-EXISTING",
                   accumulated_depreciation_l4=Decimal("500.00"))
    existing = models.FixedAssetDepreciation(
        account_id=1,
        asset_id=asset.id,
        period=PERIOD,
        amount_l2=Decimal("500.00"),
        accumulated_before_l2=Decimal("0.00"),
        accumulated_after_l2=Decimal("500.00"),
    )
    db.add(existing)
    db.commit()
    dep_before = db.query(models.FixedAssetDepreciation).count()
    move_before = db.query(AccountMove).count()
    log_before = db.query(models.OperationLog).count()

    _bind_account()
    preview = tools.batch_depreciate({"period": PERIOD, "dry_run": True})
    row = preview["preview"]["assets"][0]
    assert row["id"] == asset.id
    assert Decimal(str(row["monthly_depreciation"])) == Decimal("500.00")
    assert db.query(models.FixedAssetDepreciation).count() == dep_before
    assert db.query(AccountMove).count() == move_before
    assert db.query(models.OperationLog).count() == log_before

    actual = tools.batch_depreciate({"period": PERIOD})
    assert actual["result"]["count"] == 1
    assert actual["result"]["details"][0]["asset_id"] == asset.id
    assert Decimal(actual["result"]["details"][0]["amount"]) == Decimal("500.00")
    assert db.query(models.FixedAssetDepreciation).count() == dep_before


def test_closed_period_is_rejected_by_command_layer_for_http_and_mcp(client, db):
    from models_finance import AccountPeriod, Ledger

    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    db.add(AccountPeriod(
        ledger_id=ledger.id,
        name=PERIOD,
        date_start=date(2026, 9, 1),
        date_end=date(2026, 9, 30),
        state="closed",
    ))
    db.commit()
    _bind_account()

    with pytest.raises(BusinessError) as mcp_error:
        tools.batch_depreciate({"period": PERIOD})
    http_response = client.post(
        "/api/fixed-assets/batch-depreciate",
        params={"period": PERIOD},
        headers=HEADERS,
    )
    assert mcp_error.value.code is ErrorCode.PERIOD_CLOSED
    assert http_response.status_code == 409, http_response.text
    assert http_response.json()["error"]["code"] == ErrorCode.PERIOD_CLOSED.value
    assert http_response.json()["error"]["data"]["period"] == PERIOD

"""#191 资产类别校验的接口口径：新写非法值 422，历史自由文本只紧不松。

只紧不松的三条腿：读取不受新校验影响、旧值原样保存放行、改成清单外的新值拒绝。
"""
from datetime import date
from decimal import Decimal

import pytest
from helpers import headers, uniq

import models
from enums import ASSET_CATEGORIES, INTANGIBLE_ASSET_CATEGORIES
from errors import ErrorCode, legal_values_text
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401

LEGACY = "老板当年随手写的类别"
ILLEGAL = "随手改的类别"


def _payload(**overrides):
    payload = {

        "accumulated_depreciation": 0, "tax_rate": 0, "payment_method": 'company',
        "asset_code": uniq("FA-CAT-191"), "name": "虚构类别设备", "category": "电子设备",
        "original_value": "1200.00", "salvage_rate": "0", "useful_life": 12,
        "depreciation_method": "年限平均法", "start_date": "2026-01-01", "status": "在用",
    }
    payload.update(overrides)
    return payload


def _create(client, **overrides):
    response = client.post("/api/fixed-assets", json=_payload(**overrides), headers=headers())
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _error_of(response):
    assert response.status_code == 422, response.text
    return response.json()["error"]


def _stamp_legacy_category(db, asset_id, value=LEGACY):
    """把建好的资产改成历史自由文本，模拟新校验上线前就落库的存量行。"""
    asset = db.query(models.FixedAsset).filter(models.FixedAsset.id == asset_id).first()
    asset.category = value
    db.commit()
    return asset


def _listed_category(client, asset_id):
    items = client.get("/api/fixed-assets", headers=headers()).json()["items"]
    return next(item["category"] for item in items if item["id"] == asset_id)


def test_enums_endpoint_serves_both_asset_category_lists(client):
    """前端下拉只接 /api/enums：两个键都必须下发。"""
    values = client.get("/api/enums", headers=headers()).json()["values"]
    assert values["asset_categories"] == ASSET_CATEGORIES
    assert values["intangible_asset_categories"] == INTANGIBLE_ASSET_CATEGORIES


def test_new_illegal_category_is_rejected_with_the_chinese_list(client):
    error = _error_of(client.post("/api/fixed-assets", json=_payload(category=ILLEGAL),
                                  headers=headers()))
    assert error["code"] == "VALIDATION_ERROR"
    details = error["data"]["details"]
    assert "资产类别" in details, details
    assert legal_values_text(ASSET_CATEGORIES) in details, details
    assert ILLEGAL in details, details


def test_blank_category_means_not_filled(client):
    """留空不是非法值：界面下拉未选时送空串，按「未填」入库而不是 422。"""
    asset_id = _create(client, category="")
    assert _listed_category(client, asset_id) in (None, "")


def test_clearing_the_category_is_allowed(client, db):
    asset_id = _create(client)
    response = client.put(f"/api/fixed-assets/{asset_id}", json={"category": ""},
                          headers=headers())
    assert response.status_code == 200, response.text
    assert _listed_category(client, asset_id) in (None, "")


def test_legacy_category_still_lists(client, db):
    asset_id = _stamp_legacy_category(db, _create(client)).id
    assert _listed_category(client, asset_id) == LEGACY


def test_legacy_category_saved_unchanged_by_put(client, db):
    """旧脏值原样 PUT 不报错：界面读出什么就存回什么。"""
    asset_id = _stamp_legacy_category(db, _create(client)).id
    response = client.put(f"/api/fixed-assets/{asset_id}", json={"category": LEGACY},
                          headers=headers())
    assert response.status_code == 200, response.text
    assert _listed_category(client, asset_id) == LEGACY


@pytest.mark.parametrize("endpoint", ["put", "with_invoice"])
def test_changing_to_another_illegal_value_is_rejected(client, db, endpoint):
    """换成清单外的新值一律拒绝，两个写入口共用同一条判据。"""
    asset_id = _stamp_legacy_category(db, _create(client)).id
    if endpoint == "put":
        response = client.put(f"/api/fixed-assets/{asset_id}", json={"category": ILLEGAL},
                              headers=headers())
    else:
        response = client.put(f"/api/fixed-assets/{asset_id}/with-invoice",
                              json={"category": ILLEGAL}, headers=headers())
    error = _error_of(response)
    assert error["code"] == ErrorCode.ASSET_CATEGORY_INVALID.value
    message = error["message"]
    assert "固定资产类别" in message, message
    assert legal_values_text(ASSET_CATEGORIES) in message, message
    assert ILLEGAL not in message.split("合法值：")[1], message
    assert _listed_category(client, asset_id) == LEGACY


def test_changing_to_a_legal_value_is_accepted(client, db):
    asset_id = _stamp_legacy_category(db, _create(client)).id
    response = client.put(f"/api/fixed-assets/{asset_id}", json={"category": "机器设备"},
                          headers=headers())
    assert response.status_code == 200, response.text
    assert _listed_category(client, asset_id) == "机器设备"


def test_mcp_create_fixed_asset_requires_the_category(client, db, authenticated_cash_mcp):
    """已认证助手仍须真实资产类别；预演和执行不能自动猜类别或写账。"""
    from errors import BusinessError
    from finance_integration import get_existing_ledger_id
    from helpers import get_account_id
    from mcp_server import tools
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    from test_support.ledger_binding import discovered_test_selection
    from tests.integration.test_source_history_protected_deletions import _snap

    # The shared real-login fixture also asserts anonymous discovery is refused.
    context = tools.get_connection_context({})
    assert context["current_account"] is None
    aid = get_account_id()
    selection = discovered_test_selection(tools, {"account_id": aid,
        "instance_id": context["identity"]["instance_id"]})
    selected = tools.set_current_account(selection)
    assert selected["current_account"]["id"] == aid
    assert selected["current_account"]["ledger_uid"] == selection["ledger_uid"]
    facts = {"name": "虚构办公电脑", "cost": 3000,
             "purchase_date": "2026-06-01", "useful_life": 36,
             "salvage_rate": 0.05, "tax_rate": 0, "payment_method": "company"}
    before = _snap(db)
    for dry_run in (True, False):
        with pytest.raises(BusinessError) as caught:
            tools.create_fixed_asset({**facts, "dry_run": dry_run})
        assert caught.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert "资产类别" in caught.value.message, caught.value.message
        assert caught.value.data["field"] == "category"
        assert _snap(db) == before

    # Same actual facts plus explicitly supplied legal category: true dry-run
    # and true posting. Missing scope or another prerequisite is not a success.
    legal = {**facts, "category": "电子设备"}
    preview = tools.create_fixed_asset({**legal, "dry_run": True})
    assert preview["dry_run"] is True and preview["category"] == legal["category"]
    assert preview["amount_with_tax"] == 3000 and _snap(db) == before
    created = tools.create_fixed_asset(legal)
    assert created["ok"] is True, created
    asset = db.query(models.FixedAsset).filter_by(account_id=aid, id=created["asset_id"]).one()
    assert asset.category == legal["category"] and asset.original_value_l1 == Decimal("3000")
    assert asset.start_date_l1 == date(2026, 6, 1) and asset.useful_life_l3 == 36
    ledger_id = get_existing_ledger_id(db, aid)
    move = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type="fixed_asset",
        source_id=asset.id, state="posted", is_reversal=False).one()
    assert move.date_l1 == date(2026, 6, 1)
    lines = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger_id).all()
    assert set(lines) == {("1601", Decimal("3000"), Decimal("0")),
                          ("2202", Decimal("0"), Decimal("3000"))}
    after = _snap(db)
    for table in ("bank_accounts", "bank_transactions", "payments", "personal_advances",
                  "fixed_asset_depreciations"):
        assert after[table] == before[table]

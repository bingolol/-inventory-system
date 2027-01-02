"""低层实际写入不得把缺失操作人冒充默认用户；授权仍由正式入口负责。"""
from functools import partial

import pytest

import models
from crud.base import create_account, log_op
from crud.finance.fixed_assets import create_fixed_asset, delete_fixed_asset
from crud.finance.intangible_assets import (
    create_intangible_asset, delete_intangible_asset, update_intangible_asset,
)
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine
from schemas.finance import FixedAssetCreate, IntangibleAssetCreate, IntangibleAssetUpdate
from services.accounts import update_account_profile


def _snapshot(db):
    db.flush()
    return {
        model.__tablename__: db.execute(model.__table__.select().order_by(model.id)).all()
        for model in (
            models.Account, models.TaxpayerTypeHistory, models.OperationLog, models.AuditLog,
            models.FixedAsset, models.FixedAssetDepreciation, models.IntangibleAsset,
            models.IntangibleAssetAmortization, models.PersonalAdvance, AccountMove, AccountMoveLine,
        )
    }


@pytest.fixture
def write_cases(db):
    # 合成内存数据，只为直接检查低层落库。正式过账授权、凭证和禁删由HTTP/MCP用例覆盖。
    account = create_account(
        db, "合成明确类型", type="company", code="g40-actor",
        taxpayer_type="small_scale", urban_tax_rate_tier="city",
    )
    fixed_data = FixedAssetCreate(
        asset_code="G40-FA-1", name="合成固定资产", category="电子设备",
        original_value="600", salvage_rate="0.05", useful_life=36,
        depreciation_method="年限平均法", start_date="2026-04-30",
        accumulated_depreciation="0", status="在用", tax_rate="0", payment_method="company",
    )
    intangible_data = IntangibleAssetCreate(
        asset_code="G40-IA-1", name="合成无形资产", category="软件",
        original_value="300", useful_life=36, start_date="2026-04-30",
        accumulated_amortization="0", status="使用中",
    )
    fixed = create_fixed_asset(db, account.id, fixed_data, operator="fixture-asset")
    intangible = create_intangible_asset(db, account.id, intangible_data, operator="fixture-asset")
    new_fixed = fixed_data.model_copy(update={"asset_code": "G40-FA-2"})
    new_intangible = intangible_data.model_copy(update={"asset_code": "G40-IA-2"})
    return account, fixed, intangible, {
        "log": partial(log_op, db, account.id, "update", "account", account.id, "明确操作人"),
        "profile": partial(update_account_profile, db, account.id, "合成改名", urban_tax_rate_tier="county"),
        "fixed_create": partial(create_fixed_asset, db, account.id, new_fixed),
        "fixed_create_parent_audit": partial(create_fixed_asset, db, account.id, new_fixed, record_audit=False),
        "fixed_delete": partial(delete_fixed_asset, db, account.id, fixed.id),
        "intangible_create": partial(create_intangible_asset, db, account.id, new_intangible),
        "intangible_update": partial(update_intangible_asset, db, account.id, intangible.id,
                                     IntangibleAssetUpdate(name="合成改名资产")),
        "intangible_delete": partial(delete_intangible_asset, db, account.id, intangible.id),
    }


@pytest.mark.parametrize("case", [
    "log", "profile", "fixed_create", "fixed_create_parent_audit", "fixed_delete",
    "intangible_create", "intangible_update", "intangible_delete",
])
def test_omitted_and_invalid_operator_leave_physical_rows_unchanged(db, write_cases, case):
    _, _, _, calls = write_cases
    before = _snapshot(db)
    with pytest.raises(TypeError, match="operator"):
        calls[case]()
    assert _snapshot(db) == before
    for invalid in (None, "", "  ", 42):
        with pytest.raises(BusinessError) as failure:
            calls[case](operator=invalid)
        assert failure.value.code is ErrorCode.OPERATOR_NOT_IDENTIFIED
        assert _snapshot(db) == before


def test_explicit_operator_preserved_in_physical_operation_log(db, write_cases):
    account, fixed, intangible, calls = write_cases
    calls["log"](operator="fixture-log")
    calls["profile"](operator="fixture-profile")
    calls["intangible_update"](operator="fixture-update")
    assert account.urban_tax_rate_tier_l3 == "county"
    assert intangible.name == "合成改名资产"
    events = db.execute(models.OperationLog.__table__.select()
                        .where(models.OperationLog.account_id == account.id)
                        .order_by(models.OperationLog.id)).all()
    assert [(e.entity_type, e.entity_id, e.operation, e.operator) for e in events] == [
        ("fixed_asset", fixed.id, "create", "fixture-asset"),
        ("intangible_asset", intangible.id, "create", "fixture-asset"),
        ("account", account.id, "update", "fixture-log"),
        ("account", account.id, "update", "fixture-profile"),
        ("intangible_asset", intangible.id, "update", "fixture-update"),
    ]

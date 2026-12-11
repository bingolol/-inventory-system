"""MCP create_fixed_asset 必须走命令层：建卡同轮生成成对凭证。

原先它直调 crud 构造 FixedAssetCreate，既漏 tax_rate/payment_method/累计折旧，
又绕过 CreateFixedAssetWithJournal，结果是报字段缺；就算补上参数也只会建出
没有凭证、没有垫付明细的资产。
"""
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id
from mcp_server import tools
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType


@pytest.fixture(autouse=True)
def _clean_db(fresh_tables):
    yield


def _bind_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(),
        "instance_id": identity["instance_id"],
    })


def _asset_args(**overrides):
    payload = {
        "name": "测试服务器",
        "cost": 5000,
        "purchase_date": "2026-04-10",
        "useful_life": 60,
        "salvage_rate": 0.05,
        "category": "电子设备",
        "tax_rate": 0,
        "payment_method": "company",
    }
    payload.update(overrides)
    return payload


def _posted_lines(db, asset_id):
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.source_type == EntityType.FIXED_ASSET.value,
        AccountMove.source_id == asset_id,
        AccountMove.is_reversal == False,  # noqa: E712
    ).all()
    posted = {}
    for line, account in rows:
        debit, credit = posted.get(account.code, (Decimal("0"), Decimal("0")))
        posted[account.code] = (
            debit + Decimal(str(line.debit_l2 or 0)),
            credit + Decimal(str(line.credit_l2 or 0)),
        )
    return posted


def test_company_purchase_posts_asset_and_payable(client, db):
    _bind_account()

    result = tools.create_fixed_asset(_asset_args())

    assert result["ok"] is True
    asset_id = result["asset_id"]
    posted = _posted_lines(db, asset_id)
    assert posted["1601"] == (Decimal("5000.00"), Decimal("0"))
    assert posted["2202"] == (Decimal("0"), Decimal("5000.00"))


def test_tax_rate_splits_input_vat(client, db):
    _bind_account()

    result = tools.create_fixed_asset(_asset_args(tax_rate=0.13, cost=5000))

    posted = _posted_lines(db, result["asset_id"])
    assert posted["1601"] == (Decimal("5000.00"), Decimal("0"))
    assert posted["222102"] == (Decimal("650.00"), Decimal("0"))
    assert posted["2202"] == (Decimal("0"), Decimal("5650.00"))


def test_private_advance_posts_other_payables_and_links_advance(client, db):
    import models

    _bind_account()

    result = tools.create_fixed_asset(_asset_args(payment_method="private_advance",
                                                  advancer_name="测试垫付人"))

    posted = _posted_lines(db, result["asset_id"])
    assert posted["1601"] == (Decimal("5000.00"), Decimal("0"))
    assert posted["2241"] == (Decimal("0"), Decimal("5000.00"))
    advance = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == get_account_id(),
    ).one()
    assert advance.amount == Decimal("5000.00")
    assert advance.amount_l1 is None
    assert advance.advancer_name == "测试垫付人"


def test_dry_run_reports_tax_and_credit_account_without_writing(client, db):
    import models

    _bind_account()

    result = tools.create_fixed_asset(_asset_args(tax_rate=0.13, dry_run=True))

    assert result["dry_run"] is True
    assert result["tax_amount"] == 650.0
    assert result["amount_with_tax"] == 5650.0
    assert result["credit_account"].startswith("2202")
    assert db.query(models.FixedAsset).count() == 0


@pytest.mark.parametrize("missing", ["tax_rate", "payment_method"])
def test_settlement_facts_are_required(client, db, missing):
    _bind_account()
    arguments = _asset_args()
    arguments.pop(missing)

    with pytest.raises(BusinessError) as excinfo:
        tools.create_fixed_asset(arguments)

    assert excinfo.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert missing in str(excinfo.value.data)


def test_private_advance_requires_advancer_name(client, db):
    _bind_account()

    with pytest.raises(BusinessError) as excinfo:
        tools.create_fixed_asset(_asset_args(payment_method="private_advance"))

    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert "advancer_name" in str(excinfo.value.data)

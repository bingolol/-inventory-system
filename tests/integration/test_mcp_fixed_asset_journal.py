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
    from tests.factories import ensure_default_account
    ensure_default_account(db, account_id=get_account_id(), taxpayer_type="general", identity="confirmed")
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
    from tests.factories import ensure_default_account
    ensure_default_account(db, account_id=get_account_id(), taxpayer_type="general", identity="confirmed")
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


@pytest.mark.parametrize("kind", ["small_scale", "general"])
def test_new_company_acquisition_uses_verified_vat_basis(client, db, kind):
    """采购日小规模不拆进项：传错不建卡；总价进卡、总账和后续折旧均一致。"""
    import models
    from helpers import make_headers
    from tests.factories import ensure_default_account

    aid = get_account_id()
    ensure_default_account(db, account_id=aid, taxpayer_type=kind, identity="confirmed")
    _bind_account()
    h = make_headers("user", account_id=aid)
    request = dict(asset_code="SYN-FA-NEW", name="新店虚构设备", category="电子设备",
                   start_date="2026-04-10", original_value="5000", useful_life=60, salvage_rate="0.05",
                   accumulated_depreciation="0", depreciation_method="年限平均法", status="在用",
                   payment_method="company", tax_rate="0.13")

    def snapshot():
        db.expire_all()
        tables = (models.FixedAsset, models.FixedAssetDepreciation, models.PersonalAdvance,
                  models.Payment, models.BankTransaction, AccountMove, AccountMoveLine,
                  models.LedgerAccountBalance)
        return [db.execute(t.__table__.select().order_by(t.id)).all() for t in tables]

    before = snapshot()
    if kind == "small_scale":
        for dry in (True, False):
            with pytest.raises(BusinessError) as rejected:
                tools.create_fixed_asset(_asset_args(tax_rate=0.13, cost=5000, dry_run=dry))
            assert rejected.value.code == ErrorCode.VALIDATION_ERROR
            assert "价税合计" in rejected.value.data["details"]
            assert snapshot() == before
        rejected_http = client.post("/api/fixed-assets", json=request, headers=h)
        assert rejected_http.status_code == 422 and "价税合计" in rejected_http.text
        assert snapshot() == before
        request.update(original_value="5650", tax_rate="0")
    else:
        # 一般纳税人：不需要补价税合计，建卡前账本仍未变动（与 small_scale 支对称）。
        assert snapshot() == before
    created = client.post("/api/fixed-assets", json=request, headers=h)
    assert created.status_code == 200, created.text
    asset_id = created.json()["id"]
    db.expire_all()
    card = db.get(models.FixedAsset, asset_id)
    cost = Decimal("5650") if kind == "small_scale" else Decimal("5000")
    assert card.account_id == aid and card.original_value_l1 == cost
    lines = {"1601": (cost, 0), "2202": (0, Decimal("5650"))}
    if kind == "general":
        lines["222102"] = (Decimal("650"), 0)
    assert _posted_lines(db, asset_id) == lines
    preview = tools.batch_depreciate({"period": "2026-05", "dry_run": True})
    assert Decimal(str(preview["preview"]["total"])) == Decimal("89.46" if kind == "small_scale" else "79.17")


def test_unresolved_purchase_date_identity_cannot_claim_vat(client, db):
    """账本当前是一般身份，不代表早于基线的采购日就能拆进项。"""
    import models
    from helpers import make_headers

    created = client.post("/api/accounts", headers=make_headers("user", account_id=get_account_id()), json={
        "type": "company", "name": "虚构身份待核公司", "code": "FIXTURE-OPENING-IDENTITY",
        "taxpayer_type": "general", "urban_tax_rate_tier": "county", "initial_effective_date": "2026-05-01",
    })
    assert created.status_code == 200, created.text
    account_id = created.json()["id"]
    request = dict(asset_code="SYN-FA-PRIOR", name="虚构自用设备", category="电子设备",
                   start_date="2026-04-10", original_value="5000", useful_life=60, salvage_rate="0.05",
                   accumulated_depreciation="0", depreciation_method="年限平均法", status="在用",
                   payment_method="company", tax_rate="0.13")
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": account_id, "instance_id": identity["instance_id"]})
    try:
        for dry in (True, False):
            with pytest.raises(BusinessError) as rejected:
                tools.create_fixed_asset(_asset_args(tax_rate=0.13, cost=5000, dry_run=dry))
            assert rejected.value.code == ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
            assert rejected.value.data["reason"] == "before_baseline"
        result = client.post("/api/fixed-assets", json=request,
                             headers=make_headers("user", account_id=account_id))
        assert result.status_code == 409 and "TAXPAYER_IDENTITY_UNCONFIRMED" in result.text
        assert "before_baseline" in result.text
        db.expire_all()
        for table in (models.FixedAsset, models.FixedAssetDepreciation, models.PersonalAdvance,
                      models.Payment, models.BankTransaction, AccountMove, AccountMoveLine):
            assert db.query(table).count() == 0
    finally:
        _bind_account()


def test_fixed_asset_tool_requires_item_evidence_not_status_alone():
    import asyncio
    from mcp_server import server

    tool = next(t for t in asyncio.run(server.list_tools()) if t.name == "create_fixed_asset")
    assert "一般纳税人身份不代表本笔可抵扣" in tool.description
    assert "只问缺项" in tool.description
    assert "未核实不能猜" in tool.inputSchema["properties"]["tax_rate"]["description"]

"""MCP create_fixed_asset 必须走命令层：建卡同轮生成成对凭证。

原先它直调 crud 构造 FixedAssetCreate，既漏 tax_rate/payment_method/累计折旧，
又绕过 CreateFixedAssetWithJournal，结果是报字段缺；就算补上参数也只会建出
没有凭证、没有垫付明细的资产。
"""
from datetime import date
from decimal import Decimal
import uuid

import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from mcp_server import tools
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from finance_integration import get_existing_ledger_id
from test_support.ledger_binding import discovered_test_selection
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401
from tests.integration.test_source_history_protected_deletions import _snap


@pytest.fixture(autouse=True)
def _clean_db(fresh_tables):
    yield


@pytest.fixture
def asset_mcp(authenticated_cash_mcp):
    """A real isolated MCP login, not a numeric selection inherited from another test."""
    assert tools.get_connection_context({})["current_account"] is None


def _bind_account(account_id=None):
    target = get_account_id() if account_id is None else account_id
    ctx = tools.get_connection_context({})
    selection = discovered_test_selection(tools, {
        "account_id": target, "instance_id": ctx["identity"]["instance_id"],
    })
    selected = tools.set_current_account(selection)
    assert selected["current_account"]["id"] == target
    assert selected["current_account"]["ledger_uid"] == selection["ledger_uid"]


def _create_tax_account(client, db, kind, effective="2026-01-01"):
    # Use the real account creation operation, not an ORM mutation which can
    # leave taxpayer history, current identity and GL ownership out of step.
    import models

    created = client.post("/api/accounts", headers=make_headers(account_id=get_account_id()), json={
        "type": "company", "name": f"合成资产身份-{kind}",
        "code": f"ASSET-IDENTITY-{uuid.uuid4().hex[:12]}",
        "taxpayer_type": kind, "urban_tax_rate_tier": "county",
        "initial_effective_date": effective,
    })
    assert created.status_code == 200, created.text
    aid = created.json()["id"]
    db.expire_all()
    account = db.get(models.Account, aid)
    identity = db.query(models.TaxpayerTypeHistory).filter_by(account_id=aid).one()
    assert account.taxpayer_type_l3 == kind
    assert identity.is_initial and identity.confirmation_status == "confirmed"
    assert identity.effective_date == date.fromisoformat(effective)
    assert identity.taxpayer_type_l3 == kind
    assert get_existing_ledger_id(db, aid) is not None
    db.rollback()
    return aid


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


def _posted_lines(db, asset_id, account_id):
    ledger_id = get_existing_ledger_id(db, account_id)
    move = db.query(AccountMove).filter_by(
        ledger_id=ledger_id, source_type=EntityType.FIXED_ASSET.value,
        source_id=asset_id, state="posted", is_reversal=False,
    ).one()
    assert move.date_l1 == date(2026, 4, 10)
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.id == move.id,
        LedgerAccount.ledger_id == ledger_id,
    ).all()
    posted = {}
    for line, account in rows:
        debit, credit = posted.get(account.code, (Decimal("0"), Decimal("0")))
        posted[account.code] = (
            debit + Decimal(str(line.debit_l2 or 0)),
            credit + Decimal(str(line.credit_l2 or 0)),
        )
    assert sum(debit for debit, _ in posted.values()) == sum(credit for _, credit in posted.values())
    return posted


def _require_asset(db, result, aid, expected_cost):
    import models
    assert result["ok"] is True, result
    asset_id = result["asset_id"]
    db.expire_all()
    card = db.query(models.FixedAsset).filter_by(account_id=aid, id=asset_id).one()
    assert card.original_value_l1 == Decimal(expected_cost)
    assert card.start_date_l1 == date(2026, 4, 10)
    assert card.accumulated_depreciation_l4 == 0
    assert card.useful_life_l3 == 60 and card.salvage_rate_l3 == Decimal("0.05")
    return asset_id


def test_company_purchase_posts_asset_and_payable(client, db, asset_mcp):
    aid = get_account_id()
    _bind_account(aid)
    before = _snap(db)
    result = tools.create_fixed_asset(_asset_args())

    asset_id = _require_asset(db, result, aid, "5000.00")
    posted = _posted_lines(db, asset_id, aid)
    assert set(posted) == {"1601", "2202"}
    after = _snap(db)
    for table in ("bank_accounts", "bank_transactions", "payments", "personal_advances",
                  "fixed_asset_depreciations"):
        assert before[table] == after[table]
    assert posted["1601"] == (Decimal("5000.00"), Decimal("0"))
    assert posted["2202"] == (Decimal("0"), Decimal("5000.00"))
    # MCP已绑定账套，操作通道由正式命令入口提供，不从低层CRUD默认值猜测。
    from models import OperationLog
    log = db.query(OperationLog).filter_by(
        account_id=get_account_id(), entity_type=EntityType.FIXED_ASSET.value,
        entity_id=asset_id, operation="create",
    ).one()
    assert log.operator == "ai"


def test_tax_rate_splits_input_vat(client, db, asset_mcp):
    aid = _create_tax_account(client, db, "general")
    _bind_account(aid)

    result = tools.create_fixed_asset(_asset_args(tax_rate=0.13, cost=5000))

    asset_id = _require_asset(db, result, aid, "5000.00")
    posted = _posted_lines(db, asset_id, aid)
    assert set(posted) == {"1601", "222102", "2202"}
    assert posted["1601"] == (Decimal("5000.00"), Decimal("0"))
    assert posted["222102"] == (Decimal("650.00"), Decimal("0"))
    assert posted["2202"] == (Decimal("0"), Decimal("5650.00"))


def test_private_advance_posts_other_payables_and_links_advance(client, db, asset_mcp):
    import models

    aid = get_account_id()
    _bind_account(aid)
    before = _snap(db)
    result = tools.create_fixed_asset(_asset_args(payment_method="private_advance",
                                                  advancer_name="测试垫付人"))

    asset_id = _require_asset(db, result, aid, "5000.00")
    posted = _posted_lines(db, asset_id, aid)
    assert set(posted) == {"1601", "2241"}
    assert posted["1601"] == (Decimal("5000.00"), Decimal("0"))
    assert posted["2241"] == (Decimal("0"), Decimal("5000.00"))
    advance = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == aid,
        models.PersonalAdvance.settled_entity_type == EntityType.FIXED_ASSET.value,
        models.PersonalAdvance.settled_entity_id == asset_id,
    ).one()
    assert advance.amount == Decimal("5000.00")
    assert advance.amount_l1 is None
    assert advance.advancer_name == "测试垫付人"
    assert advance.amount_l2 == Decimal("5000.00")
    assert advance.advance_date_l1.date() == date(2026, 4, 10)
    assert advance.debit_account_code == "1601" and advance.remaining_amount == Decimal("5000.00")
    assert advance.is_reversed is False and advance.repayment_status == "unpaid"
    assert db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, aid), source_type=EntityType.PERSONAL_ADVANCE.value,
        source_id=advance.id,
    ).count() == 0
    after = _snap(db)
    for table in ("bank_accounts", "bank_transactions", "payments", "fixed_asset_depreciations"):
        assert before[table] == after[table]


def test_dry_run_reports_tax_and_credit_account_without_writing(client, db, asset_mcp):
    import models

    aid = _create_tax_account(client, db, "general")
    _bind_account(aid)
    before = _snap(db)
    result = tools.create_fixed_asset(_asset_args(tax_rate=0.13, dry_run=True))

    assert result["dry_run"] is True
    assert result["tax_amount"] == 650.0
    assert result["amount_with_tax"] == 5650.0
    assert result["credit_account"].startswith("2202")
    assert db.query(models.FixedAsset).count() == 0
    assert _snap(db) == before


@pytest.mark.parametrize("missing", ["tax_rate", "payment_method"])
def test_settlement_facts_are_required(client, db, asset_mcp, missing):
    _bind_account()
    before = _snap(db)
    arguments = _asset_args()
    arguments.pop(missing)

    with pytest.raises(BusinessError) as excinfo:
        tools.create_fixed_asset(arguments)

    assert excinfo.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert missing in str(excinfo.value.data)
    assert _snap(db) == before


def test_private_advance_requires_advancer_name(client, db, asset_mcp):
    _bind_account()
    before = _snap(db)

    with pytest.raises(BusinessError) as excinfo:
        tools.create_fixed_asset(_asset_args(payment_method="private_advance"))

    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert "advancer_name" in str(excinfo.value.data)
    assert _snap(db) == before


@pytest.mark.parametrize("kind", ["small_scale", "general"])
def test_new_company_acquisition_uses_verified_vat_basis(client, db, asset_mcp, kind):
    """采购日小规模不拆进项：传错不建卡；总价进卡、总账和后续折旧均一致。"""
    import models
    aid = _create_tax_account(client, db, kind)
    _bind_account(aid)
    h = make_headers("user", account_id=aid)
    request = dict(asset_code="SYN-FA-NEW", name="新店虚构设备", category="电子设备",
                   start_date="2026-04-10", original_value="5000", useful_life=60, salvage_rate="0.05",
                   accumulated_depreciation="0", depreciation_method="年限平均法", status="在用",
                   payment_method="company", tax_rate="0.13")

    def snapshot():
        return _snap(db)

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
    assert _posted_lines(db, asset_id, aid) == lines
    before_depreciation = _snap(db)
    preview = tools.batch_depreciate({"period": "2026-05", "dry_run": True})
    assert Decimal(str(preview["preview"]["total"])) == Decimal("89.46" if kind == "small_scale" else "79.17")
    assert _snap(db) == before_depreciation


def test_unresolved_purchase_date_identity_cannot_claim_vat(client, db, asset_mcp):
    """账本当前是一般身份，不代表早于基线的采购日就能拆进项。"""
    import models
    account_id = _create_tax_account(client, db, "general", effective="2026-05-01")
    request = dict(asset_code="SYN-FA-PRIOR", name="虚构自用设备", category="电子设备",
                   start_date="2026-04-10", original_value="5000", useful_life=60, salvage_rate="0.05",
                   accumulated_depreciation="0", depreciation_method="年限平均法", status="在用",
                   payment_method="company", tax_rate="0.13")
    _bind_account(account_id)
    before = _snap(db)
    try:
        for dry in (True, False):
            with pytest.raises(BusinessError) as rejected:
                tools.create_fixed_asset(_asset_args(tax_rate=0.13, cost=5000, dry_run=dry))
            assert rejected.value.code == ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
            assert rejected.value.data["reason"] == "before_baseline"
            assert _snap(db) == before
        result = client.post("/api/fixed-assets", json=request,
                             headers=make_headers("user", account_id=account_id))
        assert result.status_code == 409 and "TAXPAYER_IDENTITY_UNCONFIRMED" in result.text
        assert "before_baseline" in result.text
        assert _snap(db) == before
        db.expire_all()
        for table in (models.FixedAsset, models.FixedAssetDepreciation, models.PersonalAdvance,
                      models.Payment, models.BankTransaction, AccountMove, AccountMoveLine):
            assert db.query(table).count() == 0
    finally:
        _bind_account()


def test_asset_mcp_requires_actual_ledger_selection_and_generation(client, db, asset_mcp):
    import asyncio
    import json
    from mcp_server import server

    # A user calls the registered SDK endpoint. Internal zero-tax preview
    # arithmetic is not the transport's authorization boundary.
    def call(name, args):
        response = asyncio.run(server.call_tool(name, args))
        content = response if isinstance(response, list) else response.content
        return getattr(response, "isError", False), json.loads(content[0].text)

    aid = get_account_id()
    before = _snap(db)
    for dry in (True, False):
        denied, result = call("create_fixed_asset", _asset_args(dry_run=dry))
        assert denied is True and result["ok"] is False, result
        assert result["error"]["code"] == "ACCOUNT_SELECTION_REQUIRED"
        assert _snap(db) == before
    denied, ctx = call("get_connection_context", {})
    assert not denied
    book = next(row for row in ctx["accounts"] if row["id"] == aid)
    assert ctx["current_account"] is None
    denied, result = call("set_current_account", {
        "account_id": aid, "instance_id": ctx["identity"]["instance_id"],
        "ledger_uid": uuid.uuid4().hex,
    })
    assert denied is True and result["ok"] is False, result
    assert result["error"]["code"] == "LEDGER_IDENTITY_MISMATCH"
    assert tools.get_connection_context({})["current_account"] is None
    assert _snap(db) == before
    _bind_account(aid)
    assert tools.get_connection_context({})["current_account"]["ledger_uid"] == book["ledger_uid"]
    denied, result = call("create_fixed_asset", _asset_args(dry_run=True))
    assert not denied and result["dry_run"] is True and result["amount_with_tax"] == 5000.0
    assert _snap(db) == before


def test_fixed_asset_tool_requires_item_evidence_not_status_alone():
    import asyncio
    from mcp_server import server

    tool = next(t for t in asyncio.run(server.list_tools()) if t.name == "create_fixed_asset")
    assert "一般纳税人身份不代表本笔可抵扣" in tool.description
    assert "只问缺项" in tool.description
    assert "未核实不能猜" in tool.inputSchema["properties"]["tax_rate"]["description"]

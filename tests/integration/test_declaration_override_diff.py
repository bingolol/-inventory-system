"""申报更正前必须提供逐项差异，且保留不可变的原申报版本。

只确认 force 不足以授权覆盖：明确活动原版本ID、真实更正原因与来源后，
才能在原账套写入新的活动版本。实际转出金额未变不得冲正凭证；
开放期真实转出变化才可按原凭证冲正重建。HTTP 与 MCP 预演共用差异来源。
"""
from datetime import date
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id, headers
from mcp_server import tools
from test_support.ledger_binding import discovered_test_selection
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_tax_declaration import _out_invoice

VAT_PERIOD = "2026-Q2"
INCOME_PERIOD = "2026-Q3"


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始：dispatch 会真实提交，不重建就会互相污染。"""
    yield


def _bind_account():
    context = tools.get_connection_context({})
    assert context["current_account"] is None
    selection = discovered_test_selection(tools, {
        "account_id": get_account_id(), "instance_id": context["identity"]["instance_id"],
    })
    bound = tools.set_current_account(selection)["current_account"]
    assert bound["id"] == selection["account_id"]
    assert bound["ledger_uid"] == selection["ledger_uid"]


def _declare_vat(client, **overrides):
    # force 在 HTTP 入口是查询参数，放请求体里会被忽略（MCP 工具走 arguments）
    force = overrides.pop("force", False)
    payload = {"period": VAT_PERIOD, "taxpayer_type": "small_scale"}
    payload.update(overrides)
    return client.post(
        "/api/tax/declare", json=payload, headers=headers(),
        params={"force": "true"} if force else None)


def _declare_income(client, **overrides):
    force = overrides.pop("force", False)
    payload = {"period": INCOME_PERIOD, "special_business_prepaid": 0}
    payload.update(overrides)
    return client.post(
        "/api/tax/income-tax-declaration", json=payload, headers=headers(),
        params={"force": "true"} if force else None)


def _override_error(response):
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED.value, error
    assert error["action"] == "user_confirm", error
    return error["data"]


def _changes_by_field(data):
    return {row["field"]: row for row in data["changes"]}


def _version_rows(client, period=VAT_PERIOD):
    response = client.get("/api/tax/declaration-versions", headers=headers(), params={
        "tax_type": "vat", "period": period,
    })
    assert response.status_code == 200, response.text
    return response.json()


def _assert_version_rejected(client, db, current_id, **overrides):
    before = _physical_snapshot(db.get_bind())
    response = _declare_vat(client, force=True, **overrides)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == ErrorCode.VALIDATION_ERROR.value, error
    assert error["data"]["current_declaration_id"] == current_id, error
    assert _physical_snapshot(db.get_bind()) == before


class TestVAT覆盖差异:
    def test_覆盖被拒时列出新旧逐项差异(self, client, db):
        created = _declare_vat(client, declared_vat_l1="100.00")
        assert created.status_code == 200, created.text

        before = _physical_snapshot(db.get_bind())
        data = _override_error(_declare_vat(client, declared_vat_l1="150.00"))
        assert _physical_snapshot(db.get_bind()) == before

        changes = _changes_by_field(data)
        assert changes["declared_vat_l1"] == {
            "field": "declared_vat_l1",
            "label": "实际申报增值税",
            "old": 100.0,
            "new": 150.0,
            "delta": 50.0,
        }, changes.get("declared_vat_l1")
        # 旧快照标识、旧值、本次会写入的值都要给全，前端才能预填确认弹窗
        assert data["declaration_id"] == created.json()["data"]["id"]
        assert data["existing"]["declared_vat_l1"] == 100.0
        assert data["incoming"]["declared_vat_l1"] == 150.0
        # 更正不能暗示无条件冲正或删除旧快照；提示必须向用户说明真正条件。
        side_effects = data["side_effects"]
        assert any("原申报快照与来源证据永久保留" in item and "活动更正版本" in item
                   for item in side_effects)
        assert any("仅真实转出金额变化" in item and "开放期冲红重建" in item
                   and "已闭期间不得普通订正改写凭证" in item for item in side_effects)
        assert any("既有附加税与缴款原来源保留" in item and "另行核实" in item
                   for item in side_effects)

    def test_无金额差异的重复提交仍要求确认(self, client, db):
        first = _declare_vat(client, declared_vat_l1="100.00")
        assert first.status_code == 200, first.text

        before = _physical_snapshot(db.get_bind())
        data = _override_error(_declare_vat(client, declared_vat_l1="100.00"))
        assert _physical_snapshot(db.get_bind()) == before

        # 数字完全相同仍不能未经确认写入新的历史版本。
        assert data["changes"] == []
        assert data["declaration_id"] == first.json()["data"]["id"]

    @pytest.mark.parametrize("invoice_type,expected_payable", [
        ("ordinary", 0), ("special", 100),
    ])
    def test_税额变化时差异带上建议应纳(self, client, db, invoice_type, expected_payable):
        first = _declare_vat(client)
        assert first.status_code == 200, first.text
        # 用正式销项发票入口创建合成客户、服务商品、销售单和发票。普票免税与专票应纳分开。
        invoice = _out_invoice(client, db, "OVR-001", date(2026, 5, 20),
                               Decimal("10000.00"), Decimal("0.01"), invoice_type=invoice_type)
        assert invoice.account_id == get_account_id()
        before = _physical_snapshot(db.get_bind())
        data = _override_error(_declare_vat(client))
        assert _physical_snapshot(db.get_bind()) == before
        changes = _changes_by_field(data)

        assert changes["total_revenue_l1"]["old"] == 0.0
        assert changes["total_revenue_l1"]["new"] == 10000.0
        assert changes["output_tax_l1"]["old"] == 0.0
        assert changes["output_tax_l1"]["new"] == 100.0
        assert data["existing"]["vat_payable_l1"] == 0.0
        assert data["incoming"]["vat_payable_l1"] == expected_payable
        if expected_payable:
            assert changes["vat_payable_l1"]["delta"] == expected_payable
        else:
            assert "vat_payable_l1" not in changes
        assert data["existing"]["declared_vat_l1"] is None
        assert data["incoming"]["declared_vat_l1"] is None

    def test_允许覆盖后只留一条快照且金额为新值(self, client, db):
        """活动查询只有一条；物理历史保留不可变的旧版本。"""
        created = _declare_vat(client, declared_vat_l1="100.00",
                               declared_at="2026-07-15", source_evidence="合成原始VAT回执")
        assert created.status_code == 200, created.text
        original_id = created.json()["data"]["id"]
        original = _version_rows(client)[0]
        assert original["id"] == original_id and original["is_current"]

        # 旧 force-only 请求与错误原版本都必须明确拒绝且物理零写。
        _assert_version_rejected(client, db, original_id, declared_vat_l1="150.00")
        revision = {"declared_vat_l1": "150.00", "declared_at": "2026-07-16",
                    "revision_reason": "合成官方申报回执订正", "source_evidence": "合成新VAT回执"}
        _assert_version_rejected(client, db, original_id, **revision,
                                 expected_current_id=original_id + 1000)
        before = _physical_snapshot(db.get_bind())
        missing_evidence = _declare_vat(client, force=True, **{
            **revision, "source_evidence": "", "expected_current_id": original_id})
        assert missing_evidence.status_code == 422, missing_evidence.text
        error = missing_evidence.json()["error"]
        assert error["code"] == ErrorCode.VALIDATION_ERROR.value
        assert "真实更正原因与申报来源证据" in error["data"]["details"]
        assert _physical_snapshot(db.get_bind()) == before

        forced = _declare_vat(client, force=True, expected_current_id=original_id, **revision)
        assert forced.status_code == 200, forced.text
        current = forced.json()["data"]
        assert current["declared_vat_l1"] == 150.0
        assert current["supersedes_id"] == original_id and current["is_current"]
        assert current["id"] != original_id

        response = client.get("/api/tax/declarations", headers=headers())
        assert response.status_code == 200, response.text
        rows = [row for row in response.json() if row["period"] == VAT_PERIOD]
        assert len(rows) == 1 and rows[0]["id"] == current["id"], rows
        assert Decimal(str(rows[0]["declared_vat_l1"])) == Decimal("150.00")
        prior, new = _version_rows(client)
        assert prior == {**original, "is_current": False}
        assert new["id"] == current["id"] and new["supersedes_id"] == original_id
        assert Decimal(str(new["declared_vat_l1"])) == Decimal("150.00")
        assert new["source_evidence"] == revision["source_evidence"]
        assert new["revision_reason"] == revision["revision_reason"]
        assert new["is_current"]
        # 仅实际申报数改变，建议应纳未变：凭证、分录、付款与银行流水不变。
        after = dict(_physical_snapshot(db.get_bind()))
        before_rows = dict(before)
        for table in ("account_moves", "account_move_lines", "ledger_account_balances",
                      "payments", "bank_transactions", "tax_payment_registrations", "surcharge_declarations"):
            assert after[table] == before_rows[table], table
        after_revision = _physical_snapshot(db.get_bind())
        replay = _declare_vat(client, force=True, expected_current_id=original_id, **revision)
        assert replay.status_code == 200 and replay.json()["data"]["replayed"], replay.text
        assert replay.json()["data"]["id"] == current["id"]
        assert _physical_snapshot(db.get_bind()) == after_revision
        _assert_version_rejected(client, db, current["id"], expected_current_id=original_id,
                                 **{**revision, "declared_vat_l1": "151.00"})


class Test所得税覆盖差异:
    def test_覆盖被拒时列出官方事实差异(self, client):
        created = _declare_income(
            client, actual_tax_payable="100.00",
            declared_prepaid_cumulative="20.00", tax_supplement="80.00")
        assert created.status_code == 200, created.text

        data = _override_error(_declare_income(
            client, actual_tax_payable="250.00",
            declared_prepaid_cumulative="20.00", tax_supplement="230.00"))

        changes = _changes_by_field(data)
        assert changes["actual_tax_payable_l1"]["old"] == 100.0
        assert changes["actual_tax_payable_l1"]["new"] == 250.0
        assert changes["actual_tax_payable_l1"]["delta"] == 150.0
        assert changes["tax_supplement_l1"]["delta"] == 150.0
        # 第30行没变（20 → 20），不进差异列表
        assert "declared_prepaid_cumulative_l1" not in changes
        assert data["declaration_id"] == created.json()["data"]["declaration"]["id"]
        # 所得税覆盖不动凭证，副作用说明里要讲明
        assert any("不影响已生成的凭证" in item for item in data["side_effects"])

    def test_旧值缺失改成数字时差额留空(self, client):
        created = _declare_income(client)
        assert created.status_code == 200, created.text

        data = _override_error(_declare_income(
            client, actual_tax_payable="0", tax_supplement="0"))

        changes = _changes_by_field(data)
        # 从「未录入」变成 0 是变化，但差额无从计算，不能填 0 冒充
        assert changes["actual_tax_payable_l1"]["old"] is None
        assert changes["actual_tax_payable_l1"]["new"] == 0.0
        assert changes["actual_tax_payable_l1"]["delta"] is None

    def test_拿不到本次金额时不伪造零差异(self, client, db):
        from services.tax_declaration_reads import prepare_income_tax_declaration

        created = _declare_income(client)
        assert created.status_code == 200, created.text
        original = created.json()["data"]["declaration"]
        db.expire_all()
        before = _physical_snapshot(db.get_bind())
        # Read-only authority's unavailable-incoming branch: no naked dispatch or seed.
        with pytest.raises(BusinessError) as failure:
            prepare_income_tax_declaration(db, get_account_id(), INCOME_PERIOD, False)

        assert failure.value.code is ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED
        data = failure.value.data
        assert data["declaration_id"] == original["id"]
        assert data["existing"]["actual_tax_payable_l1"] is None
        assert data["incoming"] == {}
        assert _physical_snapshot(db.get_bind()) == before
        assert data["changes"] == []
        # 空 changes 不能被读成「没有差异」：必须写明为什么对不了
        assert "无法逐项对比" in data["incoming_unavailable"]


class TestMCP预览同样报差异:
    def test_增值税dry_run带出覆盖差异(self, client, db, authenticated_cash_mcp):
        created = _declare_vat(client, declared_vat_l1="100.00")
        assert created.status_code == 200, created.text
        _bind_account()
        before = _physical_snapshot(db.get_bind())

        preview = tools.declare_vat({
            "period": VAT_PERIOD, "taxpayer_type": "small_scale",
            "declared_vat_l1": "150.00", "dry_run": True,
        })

        assert preview["ok"] and preview["dry_run"]
        assert _physical_snapshot(db.get_bind()) == before
        assert preview["existing_declaration"]["id"] == created.json()["data"]["id"]
        override = preview["override"]
        assert override["declaration_id"] == created.json()["data"]["id"]
        changes = _changes_by_field(override)
        assert changes["declared_vat_l1"]["delta"] == 50.0

    def test_所得税dry_run带出覆盖差异(self, client, db, authenticated_cash_mcp):
        created = _declare_income(
            client, actual_tax_payable="100.00",
            declared_prepaid_cumulative="20.00", tax_supplement="80.00")
        assert created.status_code == 200, created.text
        _bind_account()
        before = _physical_snapshot(db.get_bind())

        preview = tools.declare_income_tax({
            "period": INCOME_PERIOD, "special_business_prepaid": 0,
            "actual_tax_payable": "250.00",
            "declared_prepaid_cumulative": "20.00",
            "tax_supplement": "230.00",
            "dry_run": True,
        })

        assert preview["ok"] and preview["dry_run"]
        assert _physical_snapshot(db.get_bind()) == before
        assert preview["existing_declaration"]["period"] == INCOME_PERIOD
        assert preview["existing_declaration"]["id"] == created.json()["data"]["declaration"]["id"]
        changes = _changes_by_field(preview["override"])
        assert changes["tax_supplement_l1"]["old"] == 80.0
        assert changes["tax_supplement_l1"]["new"] == 230.0



def test_mcp_surcharge_preview_reads_explicit_vat_and_preserves_account(client, db, authenticated_cash_mcp):
    """The third declaration reader must use the same legitimate VAT source; no preview writes."""
    _bind_account()
    payload = {"period": VAT_PERIOD, "urban_construction_tax_l1": "7",
               "education_surcharge_l1": "0", "local_education_surcharge_l1": "0",
               "dry_run": True}
    before = _physical_snapshot(db.get_bind())
    with pytest.raises(BusinessError) as exc:
        tools.declare_surcharge(payload)
    assert exc.value.code is ErrorCode.VALIDATION_ERROR
    assert "尚未申报" in exc.value.data["details"]
    assert _physical_snapshot(db.get_bind()) == before

    _out_invoice(client, db, "OVR-SURCHARGE", date(2026, 5, 20),
                 Decimal("10000.00"), Decimal("0.01"), invoice_type="special")
    vat_response = _declare_vat(client, declared_vat_l1="100.00",
                                declared_at="2026-07-15", source_evidence="合成VAT回执")
    assert vat_response.status_code == 200, vat_response.text
    vat = vat_response.json()["data"]
    request = {**payload, "vat_declaration_id": vat["id"]}
    before = _physical_snapshot(db.get_bind())
    preview = tools.declare_surcharge(request)
    assert preview["ok"] and preview["dry_run"] and preview["existing_declaration"] is None
    assert preview["suggested_amounts"]["vat_payable_l1"] == 100.0
    assert preview["user_input"] == {"urban": 7.0, "edu": 0.0, "local_edu": 0.0}
    assert _physical_snapshot(db.get_bind()) == before

    actual = client.post("/api/tax/surcharge-declaration", headers=headers(), json={
        **{key: value for key, value in request.items() if key != "dry_run"},
        "declared_at": "2026-07-15", "source_evidence": "合成实际附加税回执",
    })
    assert actual.status_code == 200, actual.text
    existing = actual.json()["data"]
    assert existing["vat_declaration_id"] == vat["id"]
    before = _physical_snapshot(db.get_bind())
    preview = tools.declare_surcharge(request)
    assert preview["ok"] and preview["dry_run"]
    assert preview["existing_declaration"]["id"] == existing["id"]
    assert preview["suggested_amounts"]["vat_payable_l1"] == 100.0
    assert _physical_snapshot(db.get_bind()) == before

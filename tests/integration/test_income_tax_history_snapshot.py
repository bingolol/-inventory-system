"""#294 企业所得税历史申报快照：助手入口开放、申报日期缺证留空、凭证报表零影响。

红线：快照是本地外部申报事实，不报送税务机关；已申报金额与账本测算分轨；
不为匹配缴款改历史数值（重复 409 确认闸、force 留审计）。
"""
from decimal import Decimal

import models
from helpers import make_headers
from models_finance import AccountMove

HEADERS = make_headers("user")


def _declare(client, period="2025", **overrides):
    payload = {
        "period": period,
        "special_business_prepaid": 0,
        "actual_tax_payable": "87.84",
        "declared_prepaid_cumulative": "0",
        "reduction_amount": "0",
        "source_evidence": "电子税务局申报查询页（历史事实）",
    }
    payload.update(overrides)
    return client.post("/api/tax/income-tax-declaration", json=payload, headers=HEADERS)


class TestDeclaredAtNoFabrication:
    """申报日期缺证留空：不传不写「今天」，显式传原样保留。"""

    def test_missing_declared_at_stays_none(self, client):
        resp = _declare(client)
        assert resp.status_code in (200, 201), resp.text
        declaration = resp.json()["data"]["declaration"]
        assert declaration["declared_at"] is None
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["id"] == declaration["id"])
        assert row["declared_at"] is None

    def test_explicit_declared_at_preserved(self, client):
        resp = _declare(client, period="2026-Q1", declared_at="2026-04-15T00:00:00")
        assert resp.status_code in (200, 201), resp.text
        assert resp.json()["data"]["declaration"]["declared_at"] == "2026-04-15T00:00:00"


class TestDeclaredVsEstimateSeparate:
    """已申报金额与重建账本测算值分轨：空账本测算为 0，申报 87.84 原样保留。"""

    def test_annual_declared_amount_preserved_alongside_estimate(self, client):
        resp = _declare(client, period="2025")
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        declaration = data["declaration"]
        assert declaration["period"] == "2025"
        assert Decimal(str(declaration["actual_tax_payable_l1"])) == Decimal("87.84")
        assert Decimal(str(declaration["tax_supplement_l1"])) == Decimal("87.84")
        assert declaration["source_evidence"] == "电子税务局申报查询页（历史事实）"
        # 测算对照单列，不覆盖申报值
        assert "system_estimate" in data and "differences" in data


class TestSnapshotNoPostingNoReportChange:
    """快照创建前后：凭证数不变、资产负债表与利润表数值不变。"""

    def test_snapshot_does_not_touch_vouchers_or_reports(self, client, db):
        bs_before = client.get("/api/financial-reports/balance-sheet",
                               params={"date": "2026-12-31"}, headers=HEADERS)
        is_before = client.get("/api/financial-reports/income-statement",
                               params={"start_date": "2026-01-01", "end_date": "2026-12-31"},
                               headers=HEADERS)
        assert bs_before.status_code == 200, bs_before.text
        assert is_before.status_code == 200, is_before.text
        moves_before = db.query(AccountMove).count()

        resp = _declare(client, period="2026-Q3", actual_tax_payable="375.42")
        assert resp.status_code in (200, 201), resp.text

        db.expire_all()
        assert db.query(AccountMove).count() == moves_before
        bs_after = client.get("/api/financial-reports/balance-sheet",
                              params={"date": "2026-12-31"}, headers=HEADERS)
        is_after = client.get("/api/financial-reports/income-statement",
                              params={"start_date": "2026-01-01", "end_date": "2026-12-31"},
                              headers=HEADERS)
        assert bs_after.json() == bs_before.json()
        assert is_after.json() == is_before.json()


class TestOverrideProtection:
    """不为匹配缴款改历史数值：重复 409 确认闸，force 重建留 delete+create 审计。"""

    def test_duplicate_requires_confirm_and_force_leaves_audit(self, client, db):
        first = _declare(client, period="2024")
        assert first.status_code in (200, 201), first.text
        old_id = first.json()["data"]["declaration"]["id"]

        dup = _declare(client, period="2024")
        assert dup.status_code == 409, dup.text
        assert dup.json()["error"]["code"] == "DECLARATION_OVERRIDE_CONFIRM_REQUIRED"

        forced = client.post("/api/tax/income-tax-declaration?force=true", json={
            "period": "2024", "special_business_prepaid": 0,
            "actual_tax_payable": "87.84", "declared_prepaid_cumulative": "0",
            "reduction_amount": "0", "source_evidence": "更正后的申报查询页",
        }, headers=HEADERS)
        assert forced.status_code in (200, 201), forced.text
        logs = db.query(models.OperationLog).filter_by(
            entity_type="income_tax_declaration").all()
        assert any(row.operation == "delete" and row.entity_id == old_id
                   and "87.84" in row.detail for row in logs)
        assert any(row.operation == "create" for row in logs)


class TestAssistantChannels:
    """助手两条通道都能记录历史快照：AI 网关与 MCP 工具。"""

    def test_ai_channel_declares_history_snapshot(self, client):
        resp = client.post("/api/tax/income-tax-declaration", json={
            "period": "2026-Q1", "special_business_prepaid": 0,
            "actual_tax_payable": "6.39", "declared_prepaid_cumulative": "0",
            "reduction_amount": "0", "source_evidence": "申报查询页（AI 通道）",
        }, headers=make_headers("ai"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True

    def test_mcp_tool_accepts_annual_period_and_passes_declared_at(self, client):
        from mcp_server import tools
        identity = tools.get_connection_context({})["identity"]
        tools.set_current_account({"account_id": 1, "instance_id": identity["instance_id"]})
        result = tools.TOOL_HANDLERS["declare_income_tax"]({
            "period": "2023", "special_business_prepaid": 0,
            "actual_tax_payable": "87.84", "declared_prepaid_cumulative": "0",
            "reduction_amount": "0", "source_evidence": "历史申报查询页（MCP）",
            "declared_at": "2024-05-20T00:00:00",
        })
        assert result["ok"] is True, result
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["period"] == "2023")
        assert Decimal(str(row["actual_tax_payable_l1"])) == Decimal("87.84")
        assert row["declared_at"] == "2024-05-20T00:00:00"
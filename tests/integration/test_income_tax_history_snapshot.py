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
        # A100000 第38行＝第36行−第37行（分摊前口径）：官方字段按原表自洽传入
        "tax_supplement": "87.84",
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

        resp = _declare(client, period="2026-Q3", actual_tax_payable="375.42",
                        tax_supplement="375.42")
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


class TestCaliberNotes:
    """#297 字段级口径标注：测算的本期数与外部申报的本年累计同表分列，不标口径会被混用。"""

    def test_list_output_carries_field_calibers(self, client):
        resp = _declare(client, period="2026-Q3")
        assert resp.status_code in (200, 201), resp.text
        # GT-D12：累计应纳随创建响应一并返回，并落进快照
        assert Decimal(str(resp.json()["data"]["declaration"][
            "cumulative_actual_tax_payable_l1"])) == Decimal("87.84")
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["period"] == "2026-Q3")
        notes = row["caliber_notes"]

        # 对照槽位：系统测算的本期数，官方表同行次按本年累计填列
        for field in ("operating_revenue_l1", "operating_cost_l1",
                      "tax_and_surcharge_l1", "operating_expenses_l1", "actual_profit_l1"):
            assert "系统测算" in notes[field] and "本期数" in notes[field], (field, notes[field])
        for field in ("operating_revenue_l1", "actual_profit_l1"):
            assert "本年累计" in notes[field], (field, notes[field])

        # 外部申报行：第30行本年累计、第32行本期应补（退）
        assert "本年累计已预缴" in notes["declared_prepaid_cumulative_l1"]
        assert "第32行" in notes["tax_supplement_l1"] and "本期应补" in notes["tax_supplement_l1"]
        assert "外部申报" in notes["actual_tax_payable_l1"]

        # 标注只增不改：数值字段与既断言逐分一致
        assert Decimal(str(row["actual_tax_payable_l1"])) == Decimal("87.84")

    def test_every_amount_field_has_caliber_and_form_version(self, client):
        """GT-D12：金额字段一个不漏，行次引用必须带表名与版本。"""
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["period"] == "2026-Q3")
        notes = row["caliber_notes"]

        amount_fields = {
            "operating_revenue_l1", "operating_cost_l1", "tax_and_surcharge_l1",
            "operating_expenses_l1", "actual_profit_l1", "tax_rate_l1",
            "tax_payable_l1", "reduction_amount_l1", "actual_tax_payable_l1",
            "declared_prepaid_cumulative_l1", "special_business_prepaid_l1",
            "tax_supplement_l1", "cumulative_actual_tax_payable_l1",
        }
        assert set(notes) == amount_fields
        for field in amount_fields:
            note = notes[field]
            assert any(token in note for token in
                       ("本季本期数", "本年累计", "年度数", "无期间口径")), (field, note)

        # 同一 schema 里 A200000 第30行（已预缴）与 A100000 第30行（应纳）不再混写：
        # 季度快照的每个行次都带表名与版本。
        for field in ("tax_payable_l1", "reduction_amount_l1", "actual_tax_payable_l1",
                      "declared_prepaid_cumulative_l1", "special_business_prepaid_l1",
                      "tax_supplement_l1"):
            assert "A200000（2021年版）" in notes[field], (field, notes[field])
        assert "A100000" not in " ".join(notes.values())

    def test_cumulative_actual_is_persisted_and_queryable(self, client):
        """GT-D12：累计应纳落进快照，GET 直接可读，不再靠「预缴+应补」反推。"""
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["period"] == "2026-Q3")
        assert Decimal(str(row["cumulative_actual_tax_payable_l1"])) == Decimal("87.84")
        assert "本年累计" in row["caliber_notes"]["cumulative_actual_tax_payable_l1"]

    def test_annual_snapshot_uses_annual_form_rows(self, client):
        """#299 年度快照按 A100000 行次标注：不再误用季度表 A200000 名称与行次。

        行次按公司实际报送的年度原表（2025 年度受理件）核对：第18行利润总额、
        第30行应纳所得税额、第31行减免、第36行实际应纳、第37行本年累计预缴、
        第45行本年实际应补（退）（第38行为分摊前口径）。年度属期测算窗口=全年，
        与年度表同口径，无「不可直接对照」错位警示；表单编号默认 A100000。
        """
        resp = _declare(client, period="2025")
        assert resp.status_code in (200, 201), resp.text
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["period"] == "2025")
        notes = row["caliber_notes"]

        # 对照槽位：年度数，与 A100000 同口径，无错位警示
        for field in ("operating_revenue_l1", "operating_cost_l1",
                      "tax_and_surcharge_l1", "operating_expenses_l1", "actual_profit_l1"):
            assert "年度数" in notes[field], (field, notes[field])
            assert "不可直接对照" not in notes[field], (field, notes[field])
        assert "A100000（现行表样）第1行 营业收入" in notes["operating_revenue_l1"]
        assert "A100000（现行表样）第18行 利润总额" in notes["actual_profit_l1"]
        assert "A100000（现行表样）第30行" in notes["tax_payable_l1"]

        # 外部申报行：原表行次 第31/36/37/45行，不出现季度表行次与旧版行号
        assert "A100000（现行表样）第31行" in notes["reduction_amount_l1"]
        assert "第31.1行" in notes["reduction_amount_l1"]
        assert "A100000（现行表样）第36行" in notes["actual_tax_payable_l1"]
        assert "A100000（现行表样）第37行" in notes["declared_prepaid_cumulative_l1"]
        assert "本年累计预缴" in notes["declared_prepaid_cumulative_l1"]
        assert "A100000（现行表样）第38行" in notes["tax_supplement_l1"]
        assert "第45行" in notes["tax_supplement_l1"]
        assert "本年实际应补（退）" in notes["tax_supplement_l1"]
        assert "分摊前口径" in notes["tax_supplement_l1"]
        for field, note in notes.items():
            assert "A200000" not in note, (field, note)
            assert "第33行" not in note and "第13行" not in note and "第26行" not in note, (field, note)

        # 表单编号默认按属期：年度 A100000
        assert row["form_version"] == "A100000"

    def test_quarterly_snapshot_keeps_quarterly_form_rows(self, client):
        """#299 季度快照维持 A200000 文案逐字不变（分表不误伤）。"""
        # 模块库共享：2026-Q3 可能已由前序用例声明过，已存在就复用
        existing = next((r for r in client.get(
            "/api/tax/income-tax-declarations", headers=HEADERS).json()
            if r["period"] == "2026-Q3"), None)
        if existing is not None:
            # 复用分支：属期与表单编号先钉住，避免空转通过（G-03）
            assert existing["period"] == "2026-Q3"
            assert existing["form_version"] == "A200000"
            row = existing
        else:
            resp = _declare(client, period="2026-Q3")
            assert resp.status_code in (200, 201), resp.text
            row = next(r for r in client.get(
                "/api/tax/income-tax-declarations", headers=HEADERS).json()
                if r["period"] == "2026-Q3")
        assert row["form_version"] == "A200000"
        assert "A200000（2021年版）第1行 营业收入" in row["caliber_notes"]["operating_revenue_l1"]
        assert "本年累计金额" in row["caliber_notes"]["operating_revenue_l1"]
        assert "第30行 本年累计已预缴" in row["caliber_notes"]["declared_prepaid_cumulative_l1"]
        assert "第32行 本期应补（退）" in row["caliber_notes"]["tax_supplement_l1"]

    def test_mcp_channel_output_carries_calibers_too(self, client):
        from mcp_server import tools
        identity = tools.get_connection_context({})["identity"]
        tools.set_current_account({"account_id": 1, "instance_id": identity["instance_id"]})
        tools.TOOL_HANDLERS["declare_income_tax"]({
            "period": "2026-Q2", "special_business_prepaid": 0,
            "actual_tax_payable": "12.34", "declared_prepaid_cumulative": "0",
            "reduction_amount": "0", "source_evidence": "申报查询页（MCP 口径标注）",
        })
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["period"] == "2026-Q2")
        assert "caliber_notes" in row
        assert "系统测算" in row["caliber_notes"]["operating_revenue_l1"]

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
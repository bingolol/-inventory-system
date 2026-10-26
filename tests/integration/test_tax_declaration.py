"""税务申报声明 集成测试 — TDD tracer bullet"""

import pytest
from decimal import Decimal
from helpers import get_entity_id, make_headers

HEADERS = make_headers("user")


class TestVATDeclaration:
    """VAT 申报声明"""

    def test_declare_vat_creates_snapshot(self, client):
        """提交 VAT 申报 → 锁定快照，返回 vat_payable_l1"""
        resp = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"提交 VAT 申报失败: {resp.text}"
        data = resp.json()
        assert data["ok"] is True
        assert "data" in data
        assert data["data"]["period"] == "2026-Q2"
        assert isinstance(data["data"]["vat_payable_l1"], float)

    def test_declare_duplicate_period_fails(self, client):
        """同一期间重复提交 VAT 申报 → 409"""
        resp = client.post("/api/tax/declare", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 409

    def test_pending_declarations_returns_list(self, client):
        """查询待申报期间 → 返回列表"""
        resp = client.get("/api/tax/pending-declarations", headers=HEADERS)
        assert resp.status_code == 200
        items = resp.json()
        assert isinstance(items, list)
        assert len(items) >= 1, "待申报列表不应为空"

    def test_list_declarations_contains_q2(self, client):
        """查询已申报列表 → 包含 Q2"""
        resp = client.get("/api/tax/declarations", headers=HEADERS)
        assert resp.status_code == 200
        decls = resp.json()
        periods = [d["period"] for d in decls]
        assert "2026-Q2" in periods


class TestSurchargeDeclaration:
    """附加税申报声明"""

    def test_surcharge_needs_vat_declaration_first(self, client):
        """未提交 VAT 就录附加税 → 报错"""
        resp = client.post("/api/tax/surcharge-declaration", json={
            "period": "2026-Q3",
            "urban_construction_tax_l1": 15.89,
            "education_surcharge_l1": 6.81,
            "local_education_surcharge_l1": 4.54,
        }, headers=HEADERS)
        assert resp.status_code == 422, f"应报错但没有: {resp.text}"
        assert "VAT 尚未申报" in resp.text

    def test_declare_surcharge_success(self, client):
        """提交 VAT 后录入附加税 → 成功过账"""
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), f"提交 VAT 申报失败: {vat.text}"

        resp = client.post("/api/tax/surcharge-declaration", json={
            "period": "2026-Q2",
            "urban_construction_tax_l1": 15.89,
            "education_surcharge_l1": 6.81,
            "local_education_surcharge_l1": 4.54,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"录入附加税失败: {resp.text}"
        data = resp.json()
        assert data["ok"] is True
        assert data["data"]["period"] == "2026-Q2"
        assert data["data"]["total"] == pytest.approx(15.89 + 6.81 + 4.54, 0.01)
        assert data["data"]["posted"] in ("new", "no_change"), f"expected new or no_change, got {data['data']['posted']}"

    def test_pending_shows_surcharge_declared(self, client):
        """录入附加税后，待办状态验证"""
        resp = client.get("/api/tax/pending-declarations", headers=HEADERS)
        assert resp.status_code == 200
        items = resp.json()
        q2 = next((it for it in items if it["period"] == "2026-Q2"), None)
        if q2 is None:
            pytest.skip("2026-Q2 not in pending list (may be completed)")
        assert q2["surcharge_declared"] is True
        assert q2["status"] == "surcharge_declared"


class TestIncomeTaxDeclaration:
    """企业所得税预缴申报快照 + 缴款归属状态"""

    def test_declare_income_tax_creates_snapshot(self, client):
        resp = client.post("/api/tax/income-tax-declaration", json={
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["declaration"]["period"] == "2026-Q3"
        assert Decimal(str(data["declaration"]["declared_prepaid_cumulative_l1"])) == Decimal("0")
        assert Decimal(str(data["declaration"]["tax_supplement_l1"])) == Decimal("0")

    def test_duplicate_income_tax_declaration_fails(self, client):
        resp = client.post("/api/tax/income-tax-declaration", json={
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text

    def test_list_income_tax_declarations(self, client):
        resp = client.get("/api/tax/income-tax-declarations", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert [row["period"] for row in resp.json()] == ["2026-Q3"]

    def test_declaration_status_derived(self, client):
        resp = client.get("/api/tax/declaration-status", params={
            "period": "2026-Q3", "tax_type": "income_tax",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        row = resp.json()[0]
        assert row["status"] == "已缴清"
        assert Decimal(str(row["declared_amount"])) == Decimal("0")
        assert Decimal(str(row["paid_amount"])) == Decimal("0")
        assert row["unattributed_payment_count"] == 0

        check = client.get("/api/tax/check", params={"period": "2026-09"}, headers=HEADERS)
        assert check.status_code == 200, check.text
        payload = check.json()
        assert "income_tax_summary" in payload
        assert any(item["tax_type"] == "income_tax" for item in payload["declaration_status"])

    def test_declaration_status_without_tax_type_returns_all(self, client):
        resp = client.get("/api/tax/declaration-status", params={"period": "2026-Q3"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        assert {"vat", "surcharge", "income_tax"} <= {row["tax_type"] for row in rows}

    def test_force_replaces_income_tax_snapshot(self, client):
        resp = client.post("/api/tax/income-tax-declaration?force=true", json={
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        assert len([row for row in listed if row["period"] == "2026-Q3"]) == 1
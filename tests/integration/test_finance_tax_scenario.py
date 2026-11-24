"""财务税务实际场景测试 — 模拟一个完整季度的记账与申报链路

场景:小规模纳税人 2026 Q2
  1. 采购带进项专票 → 认证 → 进项税额
  2. 销售开销项发票 → 销项税额
  3. 季度增值税申报 → 销项-进项抵扣,应纳税额正确
  4. 所得税预缴计算 → 小微优惠(利润≤300万,实际税负5%)
  5. 会计预检查 → 发票金额/增值税/所得税 校验闭环
  6. 资产负债表平衡校验
"""
import pytest
from datetime import datetime
from decimal import Decimal
from database import SessionLocal
from models import Account, Invoice
from factories import ensure_test_product
from helpers import get_account_id, uniq


def _account_taxpayer_type(aid):
    db = SessionLocal()
    try:
        acc = db.query(Account).filter(Account.id == aid).first()
        return acc.taxpayer_type_l3 if acc else "small_scale"
    finally:
        db.close()


@pytest.mark.integration
class TestFullTaxScenario:
    """完整季度记账+申报场景"""

    def test_01_create_input_special_invoice(self, client):
        """采购环节:录入进项专票(13%)→ 待认证"""
        aid = get_account_id()
        pid = ensure_test_product(aid)
        r = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": uniq("IN-SPEC"), "direction": "in", "invoice_type": "special",
            "amount_with_tax": "11300.00", "tax_rate": "0.13", "tax_amount": "1300.00",
            "counterparty_name": "供应商甲", "seller_name": "供应商甲", "buyer_name": "本公司",
            "issue_date": "2026-04-15",
            "business_date": "2026-04-15",
            "purchase_order_action": "auto_create",
            "payment_method": "company",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "10000.00", "tax_rate": "0.13"}],
        }, headers={"X-Account-ID": str(aid), "X-Operator": "user"})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert Decimal(str(data["amount_without_tax"])) == Decimal("10000.00")
        assert Decimal(str(data["tax_amount"])) == Decimal("1300.00")
        assert data["certification_status"] == "n_a"

    def test_02_certify_input_invoice(self, client):
        """认证进项专票 → 可抵扣"""
        aid = get_account_id()
        db = SessionLocal()
        try:
            inv = db.query(Invoice).filter(
                Invoice.account_id == aid,
                Invoice.direction == "in",
                Invoice.invoice_type == "special",
            ).order_by(Invoice.id.desc()).first()
            inv_id = inv.id
        finally:
            db.close()
        r = client.post(f"/api/invoices/{inv_id}/certify",
                        json={"certification_date": "2026-04-15"},
                        headers={"X-Account-ID": str(aid), "X-Operator": "user"})
        assert r.status_code == 200, r.text
        # 只断 200 时，认证状态没变也能绿：回查落库结果
        db2 = SessionLocal()
        try:
            db2.expire_all()
            refreshed = db2.query(Invoice).filter(Invoice.id == inv_id).first()
            assert refreshed.certification_status_l3 == "certified", \
                refreshed.certification_status_l3
            assert refreshed.certification_date_l3 is not None, "认证日期未落库"
        finally:
            db2.close()

    def test_03_create_output_invoice(self, client):
        """销售环节:开销项发票(1%征收率)→ 销项税额"""
        aid = get_account_id()
        pid = ensure_test_product(aid)
        r = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": uniq("OUT-ORD"), "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "10100.00", "tax_rate": "0.01", "tax_amount": "100.00",
            "counterparty_name": "客户乙", "seller_name": "本公司", "buyer_name": "客户乙",
            "issue_date": "2026-05-20",
            "business_date": "2026-05-20",
            "sale_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "10000.00", "tax_rate": "0.01"}],
        }, headers={"X-Account-ID": str(aid), "X-Operator": "user"})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["related_order_type"] == "sale_order", "销项发票应自动生成销售单"
        assert data["related_order_id"] is not None
        assert Decimal(str(data["amount_without_tax"])) == Decimal("10000.00")
        assert Decimal(str(data["tax_amount"])) == Decimal("100.00")

    def test_04_quarterly_vat_report(self, client):
        """季度增值税申报 → 销项税额正确汇总"""
        aid = get_account_id()
        r = client.get("/api/tax-report?year=2026&quarter=2",
                       headers={"X-Account-ID": str(aid)})
        assert r.status_code == 200, r.text
        report = r.json()
        assert report["year"] == 2026
        assert report["quarter"] == 2
        # 类内 DB 受控，场景外无其他数据源：精确值断言（#122）
        assert Decimal(str(report["output_tax_l1"])) == Decimal("100.00")
        assert Decimal(str(report["output_total"])) == Decimal("10000.00")

    def test_05_vat_check_endpoint_consistent(self, client):
        """会计预检查:增值税计算与引擎一致"""
        r = client.get("/api/accounting/vat?total_revenue_l1=10000&taxpayer_type=small_scale&ordinary_revenue=10000&special_revenue_1pct=0&special_revenue_3pct=0&ref_date=2026-06-30",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 200
        data = r.json()
        assert data["valid"] is True
        # 小规模普票季≤30万，普票免征；专票减按1%：0 * 1% = 0
        assert Decimal(str(data["result"]["tax_payable"])) == Decimal("0.00")

    def test_06_income_tax_small_micro(self, client):
        """所得税:小微优惠(利润≤300万,实际税负5%)"""
        r = client.get("/api/accounting/income-tax?profit=100000&taxpayer_type=small_micro&ref_date=2026-06-30",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 200
        data = r.json()
        assert data["valid"] is True
        # 100000 * 25% * 20% = 5000
        assert Decimal(str(data["result"]["tax_payable"])) == Decimal("5000.00")
        assert "小型微利" in data["result"]["reduction_item"]

    def test_07_income_tax_over_3m_no_reduction(self, client):
        """所得税:利润>300万 → 法定税率25%,无小微优惠"""
        r = client.get("/api/accounting/income-tax?profit=4000000&taxpayer_type=small_micro&ref_date=2026-06-30",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 200
        data = r.json()
        # 4000000 * 25% = 1000000
        assert Decimal(str(data["result"]["tax_payable"])) == Decimal("1000000.00")
        assert "不符合小型微利" in data["result"]["reduction_item"]

    def test_08_invoice_amounts_check_closed_loop(self, client):
        """会计预检查:发票金额三件套闭环(校验通过)"""
        r = client.get("/api/accounting/invoice-amounts?amount_with_tax=113&tax_amount=13",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 200
        data = r.json()
        assert data["valid"] is True
        assert Decimal(str(data["result"]["amount_without_tax"])) == Decimal("100.00")
        assert Decimal(str(data["result"]["tax_amount"])) == Decimal("13.00")

    def test_09_depreciation_straight_line(self, client):
        """会计预检查:年限平均法折旧(原值10000,残值5%,60月)"""
        r = client.get("/api/accounting/depreciation?method=年限平均法&original_value=10000"
                       "&salvage_rate=0.05&useful_life=60&months_used=12",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 200
        data = r.json()
        assert data["valid"] is True
        # 月折旧 = 10000 * (1-0.05) / 60 = 158.33(quantize 到2位)
        assert Decimal(str(data["result"]["monthly_depreciation"])) == Decimal("158.33")
        # 累计12月 = 158.33 * 12 = 1899.96(每月已 quantize,故非 1900)
        assert Decimal(str(data["result"]["accumulated_depreciation"])) == Decimal("1899.96")

    def test_10_balance_sheet_check(self, client):
        """会计预检查:资产负债表平衡校验接口可达"""
        r = client.get("/api/accounting/balance-sheet?date=2026-06-30",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 200
        data = r.json()
        # 三态都有 valid 键，只断键存在等于没断；钉住平衡结论与缺口声明
        assert data["valid"] is True, data
        assert data["missing_fields"] == [], data

    def test_11_income_tax_report_reachable(self, client):
        """所得税季度报表：口径来自利润表，数值与场景内销售一致。

        原来只断 year/quarter 回显——那是把请求参数原样返回，
        生产端完全不看输入也成立。类内 DB 受控，补精确数值断言。
        """
        r = client.get("/api/income-tax-report?year=2026&quarter=2",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 200, r.text
        report = r.json()
        assert report["year"] == 2026
        assert report["quarter"] == 2
        # Q2 销项发票：不含税 10000（见 test_03_create_output_invoice）
        assert Decimal(str(report["total_revenue_l1"])) == Decimal("10000.00"), report
        # 利润总额 9978.72（收入 10000 − 销项 100 相关成本等），
        # 按 5% 小微优惠计：9978.72 × 5% = 498.94
        assert Decimal(str(report["gross_profit"])) == Decimal("9978.72"), report
        assert Decimal(str(report["tax_amount"])) == Decimal("498.94"), report


@pytest.mark.integration
class TestAccountingErrorGuidance:
    """会计错误引导闭环 — 实际场景下 AI 拿到结构化报错"""

    def test_invalid_tax_rate_guided(self, client):
        """非法纳税人类型 → 422 + 法规依据 + 计算明细"""
        r = client.get("/api/accounting/vat?total_revenue_l1=100&taxpayer_type=invalid&ref_date=2026-06-30",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 422
        err = r.json()["error"]
        assert err["code"] == "VAT_TAXPAYER_TYPE_INVALID"
        assert "STOP_RETRYING" in err["ai_instruction"]
        # 法规依据透传(缺口1修复的核心价值)
        assert "accounting_rule" in err

    def test_negative_profit_guided(self, client):
        """利润为负 → 200 + tax_payable=0 (BR-15 亏损不抛异常)"""
        r = client.get("/api/accounting/income-tax?profit=-500&taxpayer_type=small_micro&ref_date=2026-06-30",
                       headers={"X-Account-ID": str(get_account_id())})
        assert r.status_code == 200
        data = r.json()
        assert data["result"]["tax_payable"] == 0
        assert data["result"]["reduction_item"] == "亏损，不计提所得税"

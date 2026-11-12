"""所得税检查端点：按真实账本画像 + 显式所得税口径，不再伪造 EntityProfile。

背景（实测确认）：增值税只分「小规模 / 一般纳税人」两条路，与主体类型无关；
所得税才按主体类型分流（个体户不缴企业所得税）。两个维度必须分开取值。

本文件钉住三件事：
1. 个体户账本不传口径时，按账本事实算出「不缴企业所得税」，不被当成小型微利；
2. 传口径时只覆盖所得税这一个维度，增值税身份与附加税减半仍是账本事实；
3. 非法口径被拒绝，不静默回落。
"""
from datetime import date, datetime

import pytest

from models import Account, TaxpayerTypeHistory

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _account(db, account_id: int, *, account_type: str, taxpayer_type: str,
             surcharge_halved: bool = False) -> dict:
    db.add(Account(
        id=account_id, name=f"所得税口径测试 {account_id}", code=f"itc-{account_id}",
        type=account_type, taxpayer_type_l3=taxpayer_type,
        surcharge_halved_l3=surcharge_halved, urban_tax_rate_tier_l3="city",
        # GT-D10：小规模也要过人数/资产两道门；默认给合法小微事实，避免降为 25%
        employee_count_l3=10, total_assets_l3=1000000,
    ))
    db.add(TaxpayerTypeHistory(
        account_id=account_id, taxpayer_type_l3=taxpayer_type,
        effective_period="2026-01", effective_date=date(2026, 1, 1),
        basis="测试基线", confirmation_status="confirmed",
        confirmed_at=datetime(2026, 1, 1), is_initial=True))
    db.commit()
    return {**HEADERS, "X-Account-ID": str(account_id)}


class TestIndividualBusinessDoesNotPayCorporateIncomeTax:
    def test_individual_business_profile_is_personal(self, client, db):
        """个体户账本：不传口径 → 按账本事实走 personal，应纳企业所得税为 0。"""
        headers = _account(db, 201, account_type="individual_business",
                           taxpayer_type="small_scale")
        resp = client.get(
            "/api/accounting/income-tax?profit=500000&ref_date=2026-06-30",
            headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["valid"] is True
        assert body["result"]["tax_payable"] == 0.0, "个体户不缴企业所得税"
        assert body["result"]["tax_rate"] == 0.0
        assert "个人所得税" in body["result"]["reduction_item"]
        assert any("personal" in rule for rule in body["rules"])

    def test_company_small_scale_gets_small_micro(self, client, db):
        """同规模的公司账本：走 small_micro，享受小微优惠（对照组）。"""
        headers = _account(db, 202, account_type="company",
                           taxpayer_type="small_scale")
        resp = client.get(
            "/api/accounting/income-tax?profit=500000&ref_date=2026-06-30",
            headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # 500000 × 25% × 20% = 25000
        assert body["result"]["tax_payable"] == 25000.0
        assert "小型微利企业减免" in body["result"]["reduction_item"]


class TestCaliberOverrideKeepsOtherDimensions:
    def test_override_keeps_account_surcharge_halving(self, client, db):
        """显式口径只换所得税算法，附加税减半仍是账本配置。"""
        headers = _account(db, 203, account_type="company",
                           taxpayer_type="general", surcharge_halved=True)
        resp = client.get(
            "/api/accounting/income-tax?profit=200000&income_type=small_micro"
            "&ref_date=2026-06-30", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["result"]["surcharge_halved_l3"] is True, "减半取账本配置，不随口径变"
        assert body["result"]["tax_payable"] == 10000.0  # 200000 × 5%

    def test_taxpayer_qualification_is_normalized(self, client, db):
        """传纳税人资格 small_scale 时归一为 small_micro（兼容旧调用）。"""
        headers = _account(db, 204, account_type="company",
                           taxpayer_type="general")
        resp = client.get(
            "/api/accounting/income-tax?profit=500000&income_type=small_scale"
            "&ref_date=2026-06-30", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"]["tax_payable"] == 25000.0

    def test_general_caliber_on_small_scale_account(self, client, db):
        """公司小规模账本显式传 general → 按法定 25%，不受小微优惠。"""
        headers = _account(db, 205, account_type="company",
                           taxpayer_type="small_scale")
        resp = client.get(
            "/api/accounting/income-tax?profit=500000&income_type=general"
            "&ref_date=2026-06-30", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"]["tax_payable"] == 125000.0


class TestIllegalCaliberRejected:
    # 每个参数各用独立账本 id：参数化用例共用一个 id 会撞 UNIQUE 约束。
    @pytest.mark.parametrize("account_id, value", [
        (206, "personal_tax"), (207, "small"), (208, "unknown"), (209, "GENERAL"),
    ])
    def test_illegal_caliber_is_rejected(self, client, db, account_id, value):
        headers = _account(db, account_id, account_type="company",
                           taxpayer_type="small_scale")
        resp = client.get(
            f"/api/accounting/income-tax?profit=100000&income_type={value}"
            "&ref_date=2026-06-30", headers=headers)
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"

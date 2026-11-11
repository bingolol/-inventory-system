"""错误通道迁移接口断言（T2，issue #3）

锁 (HTTP status, code, action) 三元组：账本不存在 → 404 / ACCOUNT_NOT_FOUND / user_select。
覆盖账本家族的 HTTP 可达路径；crud 层两处（税务申报取数、报表快照）由
test_error_channels.py 护栏 + 同形修改保证。
"""
import pytest


@pytest.mark.integration
class TestAccountNotFoundChannel:
    """账本不存在时全部路径统一 ACCOUNT_NOT_FOUND（Q2 归位）"""

    def test_income_tax_report_account_missing(self, client):
        r = client.get("/api/income-tax-report?year=2026",
                       headers={"X-Account-ID": "999999"})
        assert r.status_code == 404
        err = r.json()["error"]
        assert err["code"] == "ACCOUNT_NOT_FOUND"
        assert err["action"] == "user_select"
        assert "账本不存在" in err["message"]

    def test_update_account_missing(self, client):
        r = client.put("/api/accounts/999999", json={"name": "改名"},
                       headers={"X-Account-ID": "999999"})
        assert r.status_code == 404
        err = r.json()["error"]
        assert err["code"] == "ACCOUNT_NOT_FOUND"
        assert err["action"] == "user_select"

    def test_delete_account_missing(self, client):
        r = client.delete("/api/accounts/999999",
                          headers={"X-Account-ID": "999999"})
        assert r.status_code == 404
        err = r.json()["error"]
        assert err["code"] == "ACCOUNT_NOT_FOUND"
        assert err["action"] == "user_select"

    def test_vat_declare_account_missing_not_500(self, client):
        """幽灵码事故回归：账本缺失曾因 ErrorCode.NOT_FOUND 属性不存在返回 500"""
        r = client.post("/api/tax/declare", json={"period": "2026-Q1"},
                        headers={"X-Account-ID": "999999"})
        assert r.status_code == 404
        err = r.json()["error"]
        assert err["code"] == "ACCOUNT_NOT_FOUND"
        assert err["action"] == "user_select"


@pytest.mark.integration
class TestErrorChannelMigrationT3:
    """发票 PDF 端点归位 + 三处业务校验迁入 BusinessError（issue #4）"""

    def test_invoice_pdf_invoice_missing(self, client):
        r = client.get("/api/invoices/999999/pdf",
                       headers={"X-Account-ID": "1"})
        assert r.status_code == 404
        err = r.json()["error"]
        assert err["code"] == "INVOICE_NOT_FOUND"
        assert err["action"] == "none"

    def test_invoice_pdf_file_missing(self, client, db):
        from datetime import datetime
        import models
        inv = models.Invoice(
            account_id=1, invoice_no="T-ERR-001", direction="in",
            invoice_type="ordinary", tax_rate_l1=0.01,
            amount_without_tax_l1=100, tax_amount_l1=1, amount_with_tax_l1=101,
            counterparty_name="测试供应商", issue_date_l1=datetime(2026, 1, 1),
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(inv)
        db.commit()
        r = client.get(f"/api/invoices/{inv.id}/pdf",
                       headers={"X-Account-ID": "1"})
        assert r.status_code == 404
        err = r.json()["error"]
        assert err["code"] == "INVOICE_PDF_NOT_FOUND"
        assert err["action"] == "user_input"

    def test_depreciation_check_salvage_undetermined(self, client):
        r = client.get("/api/accounting/depreciation",
                       params={"method": "年限平均法", "original_value": 10000,
                               "useful_life": 60, "months_used": 12},
                       headers={"X-Account-ID": "1"})
        assert r.status_code == 422
        err = r.json()["error"]
        assert err["code"] == "VALIDATION_ERROR"
        assert err["action"] == "user_input"
        assert "残值率" in err["message"]

    def test_opening_balance_all_zero(self, client):
        body = {
                "force": False,"date": "2026-01-01", "cash_balance": 0, "bank_balance": 0,
                "accounts_receivable": 0, "inventory_value": 0,
                "fixed_assets_original": 0, "accumulated_depreciation": 0,
                "intangible_assets_original": 0, "accumulated_amortization": 0,
                "accounts_payable": 0, "tax_payable": 0,
                "long_term_borrowings": 0, "paid_in_capital": 0,
                "retained_earnings": 0}
        r = client.post("/api/opening-balances", json=body,
                        headers={"X-Account-ID": "1"})
        assert r.status_code == 422
        err = r.json()["error"]
        assert err["code"] == "VALIDATION_ERROR"

    def test_pending_declarations_without_identity_history_is_readable_block(self, client, db):
        import models
        acct = models.Account(name="无纳税人类型账本", type="company",
                              code="no-taxpayer", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
        db.add(acct)
        db.commit()
        # 属期类型不再由账本当前类型或格式猜测：没有身份历史时必须给出
        # TAXPAYER_IDENTITY_UNCONFIRMED 的 409 阻断，而不是 200 空列表或 500。
        acct.taxpayer_type_l3 = ""
        db.commit()
        r = client.get("/api/tax/pending-declarations",
                       headers={"X-Account-ID": str(acct.id)})
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"


@pytest.mark.integration
class TestErrorChannelMigrationT5:
    """硬编码错误 JSON 对齐注册表（issue #6）：action 以 ERROR_REGISTRY 为单一真相源"""

    def test_generic_500_action_contacts_admin(self, monkeypatch):
        """通用异常处理器的 action 必须与注册表一致（contact_admin，曾漂移为 none）"""
        from test_support.http_client import IsolatedTestClient
        from main import app
        import routers.income_tax as income_tax_mod

        def boom(*args, **kwargs):
            raise RuntimeError("测试注入故障")

        monkeypatch.setattr(income_tax_mod, "generate_income_statement", boom)
        with IsolatedTestClient(app, raise_server_exceptions=False) as c:
            r = c.get("/api/income-tax-report?year=2026",
                      headers={"X-Account-ID": "1", "X-Operator": "user"})
        assert r.status_code == 500
        err = r.json()["error"]
        assert err["code"] == "INTERNAL_ERROR"
        assert err["action"] == "contact_admin"

    def test_readonly_block_action_matches_registry(self, client):
        """只读拦截的 action 必须与注册表一致（none，曾漂移为 user_input）"""
        r = client.delete("/api/invoices/1", headers={"X-Account-ID": "1"})
        assert r.status_code == 403
        err = r.json()["error"]
        assert err["code"] == "READONLY_DATA"
        assert err["action"] == "none"

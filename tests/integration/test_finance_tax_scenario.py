"""财务税务实际场景测试 — 模拟一个完整季度的记账与申报链路

场景:小规模纳税人 2026 Q2
  1. 真实期初库存1000×10与采购进项专票 → 如实记录认证（小规模不抵扣）
  2. 销售开销项发票 → 销项税额
  3. 季度增值税系统测算 → 销项票税额与小规模普票免征分开核实
  4. 所得税预缴计算 → 小微优惠(利润≤300万,实际税负5%)
  5. 会计预检查 → 发票金额/增值税/所得税 校验闭环
  6. 资产负债表平衡校验
"""
import pytest
from decimal import Decimal
from models import Account, Invoice, Inventory, StockMove, PurchaseOrder
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from factories import api_create_product, api_create_opening_stock, api_create_supplier, api_create_customer
from helpers import get_account_id, make_headers, uniq
from services.accounting_periods import get_ledger
from errors import ErrorCode
from account_codes import INVENTORY_GOODS, PAID_IN_CAPITAL


def _input_invoice(db, aid):
    db.expire_all()
    return db.query(Invoice).filter_by(account_id=aid, direction="in", invoice_type="special").one()


def _inventory(db, aid, pid):
    db.expire_all()
    return db.query(Inventory).filter_by(account_id=aid, product_id=pid).one()


@pytest.mark.integration
class TestFullTaxScenario:
    """完整季度记账+申报场景"""

    def test_01_create_input_special_invoice(self, client, db):
        """真实期初存货与采购进项专票(13%)：保留原1000件、10元成本。"""
        aid = get_account_id()
        headers = make_headers(account_id=aid)
        assert db.get(Account, aid).taxpayer_type_l3 == "small_scale"
        pid, _ = api_create_product(client, headers, purchase_price="10.00", sale_price="20.00")
        api_create_opening_stock(client, headers, [(pid, 1000, Decimal("10.00"))], date="2026-01-01")
        opening = _inventory(db, aid, pid)
        assert opening.quantity_l4 == 1000 and opening.total_value_l4 == Decimal("10000.00")
        assert opening.average_cost_l4 == Decimal("10.00")
        ledger_id = get_ledger(db, aid).id
        opening_move = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type="opening_balance", state="posted").one()
        opening_lines = db.query(AccountMoveLine, LedgerAccount.code).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id == opening_move.id, LedgerAccount.ledger_id == ledger_id).all()
        assert any(code == INVENTORY_GOODS and line.debit_l2 == Decimal("10000.00") for line, code in opening_lines)
        assert any(code == PAID_IN_CAPITAL and line.credit_l2 == Decimal("10000.00") for line, code in opening_lines)
        supplier_id, _ = api_create_supplier(client, headers, name="供应商甲")
        r = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": uniq("IN-SPEC"), "direction": "in", "invoice_type": "special",
            "amount_with_tax": "11300.00", "tax_rate": "0.13", "tax_amount": "1300.00",
            "counterparty_name": "供应商甲", "seller_name": "供应商甲", "buyer_name": "本公司",
            "issue_date": "2026-04-15",
            "business_date": "2026-04-15",
            "purchase_order_action": "auto_create", "purpose": "resale",
            "payment_method": "company", "partner_id": supplier_id,
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "10000.00", "tax_rate": "0.13"}],
        }, headers={"X-Account-ID": str(aid), "X-Operator": "user"})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert Decimal(str(data["amount_without_tax"])) == Decimal("10000.00")
        assert Decimal(str(data["tax_amount"])) == Decimal("1300.00")
        assert data["certification_status"] == "n_a"
        invoice = _input_invoice(db, aid)
        assert invoice.amount_with_tax_l1 == Decimal("11300.00")
        assert invoice.related_order_type == "purchase_order"
        order = db.query(PurchaseOrder).filter_by(account_id=aid, id=invoice.related_order_id).one()
        assert order.supplier_id == supplier_id and order.total_price_l1 == Decimal("11300.00")
        assert len(order.items) == 1 and order.items[0].product_id == pid
        inbound = _inventory(db, aid, pid)
        assert inbound.quantity_l4 == 1001 and inbound.total_value_l4 == Decimal("21300.00")

    def test_02_certify_input_invoice(self, client, db):
        """如实登记进项专票认证事实；小规模身份不因此取得进项抵扣。"""
        aid = get_account_id()
        inv = _input_invoice(db, aid)
        inv_id = inv.id
        original = (inv.invoice_no, inv.amount_without_tax_l1, inv.tax_amount_l1, inv.amount_with_tax_l1, inv.related_order_id)
        url = f"/api/invoices/{inv_id}/certify"
        headers = make_headers(account_id=aid)
        r = client.post(url, json={"certification_date": "2026-04-15"}, headers=headers)
        assert r.status_code == 200, r.text
        refreshed = _input_invoice(db, aid)
        assert refreshed.certification_status_l3 == "certified", refreshed.certification_status_l3
        assert refreshed.certification_date_l3 is not None, "认证日期未落库"
        assert str(refreshed.certification_date_l3)[:10] == "2026-04-15"
        assert (refreshed.invoice_no, refreshed.amount_without_tax_l1, refreshed.tax_amount_l1,
                refreshed.amount_with_tax_l1, refreshed.related_order_id) == original
        moves = tuple(db.execute(AccountMove.__table__.select().order_by(AccountMove.id)).all())
        assert client.post(url, json={"certification_date": "2026-04-15"}, headers=headers).status_code == 200
        changed = client.post(url, json={"certification_date": "2026-04-16"}, headers=headers)
        assert changed.status_code == 403, changed.text
        assert changed.json()["error"]["code"] == ErrorCode.READONLY_DATA.value
        assert str(_input_invoice(db, aid).certification_date_l3)[:10] == "2026-04-15"
        assert tuple(db.execute(AccountMove.__table__.select().order_by(AccountMove.id)).all()) == moves

    def test_03_create_output_invoice(self, client, db):
        """销售环节:开销项发票(1%征收率)→ 销项税额; 使用实际同一批采购存货。"""
        aid = get_account_id()
        purchase = db.query(PurchaseOrder).filter_by(account_id=aid, id=_input_invoice(db, aid).related_order_id).one()
        assert len(purchase.items) == 1
        pid = purchase.items[0].product_id
        assert _inventory(db, aid, pid).quantity_l4 == 1001
        customer_id, _ = api_create_customer(client, make_headers(account_id=aid), name="客户乙")
        r = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": uniq("OUT-ORD"), "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "10100.00", "tax_rate": "0.01", "tax_amount": "100.00",
            "counterparty_name": "客户乙", "seller_name": "本公司", "buyer_name": "客户乙",
            "issue_date": "2026-05-20",
            "business_date": "2026-05-20",
            "sale_order_action": "auto_create", "partner_id": customer_id,
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "10000.00", "tax_rate": "0.01"}],
        }, headers={"X-Account-ID": str(aid), "X-Operator": "user"})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["related_order_type"] == "sale_order", "销项发票应自动生成销售单"
        assert data["related_order_id"] is not None
        assert Decimal(str(data["amount_without_tax"])) == Decimal("10000.00")
        assert Decimal(str(data["tax_amount"])) == Decimal("100.00")
        db.expire_all()
        stock = db.query(StockMove).filter_by(account_id=aid, product_id=pid,
               source_type="sale_order", source_id=data["related_order_id"]).one()
        assert stock.quantity_l1 == -1 and abs(stock.total_cost_l2) == Decimal("21.28")
        assert _inventory(db, aid, pid).quantity_l4 == 1000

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
        # 合成进项票的票面税额1300保持原样，但小规模不享受进项抵扣；
        # 法定普票免征测算为零，不把票面销项100虚构成已申报/已缴款事实。
        assert Decimal(str(report["input_tax_l1"])) == Decimal("0.00")
        assert Decimal(str(report["tax_payable"])) == Decimal("0.00")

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
        # 利润总额 9978.72（不含税收入10000 − 同源出库成本21.28），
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

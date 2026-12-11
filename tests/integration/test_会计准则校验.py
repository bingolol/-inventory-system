"""会计准则校验测试 — 验证财务数据是否符合《小企业会计准则》

依据: 财会〔2011〕17 号《小企业会计准则》
测试目标:
  1. 验证资产负债表恒等式: 资产 = 负债 + 所有者权益
  2. 验证利润表计算准确性
  3. 验证增值税计算合规性
  4. 验证所得税计算合规性
  5. 验证发票金额计算规则
  6. 验证固定资产折旧计算
  7. 验证双口径计算（税务口径 vs 经营口径）

会计恒等式:
  - 资产 = 负债 + 所有者权益
  - 净利润 = 利润总额 - 所得税费用
  - 应纳增值税 = 销项税额 - 进项税额
"""

import pytest
import time
import uuid
from decimal import Decimal, ROUND_HALF_UP
from database import SessionLocal, set_maintenance_mode
from models import Account, OpeningBalance, BankAccount, Product, Inventory, StockMove
from factories import ensure_test_product
from helpers import extract_data, make_headers, round2

ACCOUNT_ID = 1
HEADERS = make_headers("accounting_test")


def _seed_inspection_data(client):
    """给巡检类造最小数据集：一张销项发票（含销售单）+ 一笔费用。

    巡检用例是 `for x in items[:10]` 形状，列表为空时循环零次执行、
    一条断言都不跑却仍报绿；这里保证列表非空。
    """
    pid = ensure_test_product(ACCOUNT_ID)
    invoice = client.post("/api/invoices/quick", json={
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": f"ACC-CHK-{uuid.uuid4().hex[:8]}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "113.00", "tax_rate": "0.13", "tax_amount": "13.00",
        "counterparty_name": "巡检客户", "seller_name": "本公司",
        "buyer_name": "巡检客户", "issue_date": "2026-06-20",
        "business_date": "2026-06-20",
        "sale_order_action": "auto_create",
        "items": [{"product_id": pid, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.13"}],
    }, headers=HEADERS)
    assert invoice.status_code == 200, invoice.text
    expense = client.post("/api/expenses", json={
        "functional_category": "管理费用", "payment_status": "unpaid",
        "category": "房租", "amount": f"{100 + uuid.uuid4().int % 900}.00",
        "expense_date": "2026-06-20", "payment_method": "company",
        "request_id": f"acc-chk-{uuid.uuid4().hex[:8]}",
    }, headers=HEADERS)
    assert expense.status_code in (200, 201), expense.text


@pytest.fixture(scope="function")
def seed_opening_balance():
    """函数级播种：清理预存数据 + 创建期初余额 + 库存 + 银行账户。

    不能用 module/autouse：conftest 的 _reset_db 是 class 级 autouse，会在每个
    测试类前重建全库，把模块级播种的数据清掉；只有显式请求本 fixture 的测试
    （播种后立即校验期初数据的用例）才能保证数据在场。
    """
    from datetime import date, datetime
    from decimal import Decimal
    from database import SessionLocal, get_engine

    set_maintenance_mode(True)
    # 使用原始 sqlite3 连接清理业务数据（不删 opening_balances，仅更新）
    raw = get_engine().raw_connection()
    raw.execute("PRAGMA foreign_keys=OFF")
    for tname in ["account_move_lines", "account_moves", "stock_moves",
                   "receipts", "payments", "invoice_items", "invoices",
                   "fixed_assets", "sale_items", "sale_orders",
                   "purchase_items", "purchase_orders", "expenses",
                   "opening_balances"]:
        raw.execute(f"DELETE FROM {tname}")
    raw.execute(f"DELETE FROM inventory WHERE account_id={ACCOUNT_ID}")
    raw.execute(f"DELETE FROM bank_accounts WHERE account_id={ACCOUNT_ID}")
    raw.execute("PRAGMA foreign_keys=ON")
    raw.commit()
    raw.close()

    db = SessionLocal()
    try:
        ob = OpeningBalance(account_id=ACCOUNT_ID)
        ob.date_l1 = date(2026, 1, 1)
        ob.cash_balance_l1 = Decimal('10000.00')
        ob.bank_balance_l1 = Decimal('50000.00')
        ob.accounts_receivable_l1 = Decimal('5000.00')
        ob.inventory_value_l1 = Decimal('20000.00')
        ob.fixed_assets_original_l1 = Decimal('0')
        ob.accumulated_depreciation_l1 = Decimal('0')
        ob.intangible_assets_original_l1 = Decimal('0')
        ob.accumulated_amortization_l1 = Decimal('0')
        ob.accounts_payable_l1 = Decimal('0')
        ob.tax_payable_l1 = Decimal('0')
        ob.long_term_borrowings_l1 = Decimal('0')
        ob.paid_in_capital_l1 = Decimal('50000.00')
        ob.retained_earnings_l1 = Decimal('35000.00')
        if not ob.id:
            db.add(ob)
        db.flush()
        # 期初余额必须过账到总账：报表只读总账，期初回退已删除（#410）
        from finance_integration import post_journal
        from operation_result import EntityType
        post_journal(db, ACCOUNT_ID, EntityType.OPENING_BALANCE.value, {
            "lines": [
                {"account_code": "1001", "debit": Decimal('10000.00'), "credit": Decimal('0')},
                {"account_code": "1002", "debit": Decimal('50000.00'), "credit": Decimal('0')},
                {"account_code": "1122", "debit": Decimal('5000.00'), "credit": Decimal('0')},
                {"account_code": "1405", "debit": Decimal('20000.00'), "credit": Decimal('0')},
                {"account_code": "3001", "debit": Decimal('0'), "credit": Decimal('50000.00')},
                {"account_code": "4104", "debit": Decimal('0'), "credit": Decimal('35000.00')},
            ],
            "date": "2026-01-01",
            "source_model": EntityType.OPENING_BALANCE.value,
            "source_id": ob.id,
        })

        product = Product(
            account_id=ACCOUNT_ID,
            name=f"测试产品-{int(datetime.now().timestamp())}",
            sku=f"OB-{int(datetime.now().timestamp())}",
            unit="个",
            purchase_price_l3=Decimal('50.00'),
            sale_price_l3=Decimal('100.00'),
            track_inventory_l3=True,
            category="测试",
        )
        db.add(product)
        db.flush()
        inv = Inventory(
            account_id=ACCOUNT_ID,
            product_id=product.id,
            quantity_l4=200,
            average_cost_l4=Decimal('100.00'),
            total_value_l4=Decimal('20000.00'),
        )
        db.add(inv)
        db.flush()
        # AS-03: 库存真相源为 StockMove，需保留期初流水与 Inventory 一致
        db.add(StockMove(
            account_id=ACCOUNT_ID, product_id=product.id,
            quantity_l1=Decimal('200'), unit_cost_l2=Decimal('100.00'),
            total_cost_l2=Decimal('20000.00'),
            source_type='inventory_adjustment', source_id=0,
            move_date_l1=datetime(2026, 1, 1),
        ))
        bank = BankAccount(
            account_id=ACCOUNT_ID,
            bank_name="测试银行",
            account_number="6222021234567890",
            balance_l4=Decimal('60000.00'),
        )
        db.add(bank)
        db.commit()
    finally:
        db.close()
        set_maintenance_mode(False)


# ═══════════════════════════════════════════════════════════════
# 1. 资产负债表恒等式校验
# ═══════════════════════════════════════════════════════════════
class TestBalanceSheetEquation:
    """资产负债表恒等式: 资产 = 负债 + 所有者权益"""

    def test_balance_sheet_equation_2026_q1(self, client):
        """Q1资产负债表恒等式校验"""
        resp = client.get("/api/financial-reports/balance-sheet",
                         params={"date": "2026-03-31"},
                         headers=HEADERS)
        assert resp.status_code == 200, f"资产负债表接口失败: {resp.text}"
        data = resp.json()
        # 验证恒等式
        # 三个字段必须存在：`.get(k, 0)` 会让「字段全缺」退化成 0 == 0 而恒真
        for key in ("total_assets", "total_liabilities", "total_equity"):
            assert key in data, f"资产负债表缺少 {key}"
        total_assets = Decimal(str(data["total_assets"]))
        total_liabilities = Decimal(str(data["total_liabilities"]))
        total_equity = Decimal(str(data["total_equity"]))

        # 允许±0.01的容差（浮点数精度问题）
        diff = abs(total_assets - (total_liabilities + total_equity))
        assert diff <= Decimal('0.01'), \
            f"资产负债表不平衡: 资产({total_assets}) ≠ 负债({total_liabilities}) + 权益({total_equity}), 差异: {diff}"

    def test_balance_sheet_equation_2026_q2(self, client):
        """Q2资产负债表恒等式校验"""
        resp = client.get("/api/financial-reports/balance-sheet",
                         params={"date": "2026-06-30"},
                         headers=HEADERS)
        assert resp.status_code == 200, f"资产负债表接口失败: {resp.text}"
        data = resp.json()
        for key in ("total_assets", "total_liabilities", "total_equity"):
            assert key in data, f"资产负债表缺少 {key}"
        total_assets = Decimal(str(data["total_assets"]))
        total_liabilities = Decimal(str(data["total_liabilities"]))
        total_equity = Decimal(str(data["total_equity"]))

        diff = abs(total_assets - (total_liabilities + total_equity))
        assert diff <= Decimal('0.01'), \
            f"资产负债表不平衡: 资产({total_assets}) ≠ 负债({total_liabilities}) + 权益({total_equity}), 差异: {diff}"

    def test_balance_sheet_detail_structure(self, client):
        """验证资产负债表明细结构"""
        resp = client.get("/api/financial-reports/balance-sheet",
                         params={"date": "2026-06-30"},
                         headers=HEADERS)
        assert resp.status_code == 200, f"资产负债表接口失败: {resp.text}"
        data = resp.json()
        # 验证资产类科目存在
        assert "total_assets" in data, "资产负债表缺少资产总计"
        assert "total_liabilities" in data, "资产负债表缺少负债总计"
        assert "total_equity" in data, "资产负债表缺少权益总计"

    def test_balance_sheet_no_double_count_fixed_assets(self, client):
        """应付账款不含固定资产双重计算（单一真相源：应付账款=采购单未付款+费用未付款）"""
        from database import SessionLocal
        import models
        from sqlalchemy import func as sqlfunc

        resp = client.get("/api/financial-reports/balance-sheet",
                         params={"date": "2026-12-31"},
                         headers=HEADERS)
        assert resp.status_code == 200, f"资产负债表接口返回 {resp.status_code}: {resp.text}"
        data = resp.json()
        accounts_payable = Decimal(str(data["accounts_payable"]))

        # 手工算单一真相源的应付账款：采购单未付款 + 费用未付款
        db = SessionLocal()
        try:
            po_payable = db.query(sqlfunc.sum(models.PurchaseOrder.total_price_l1)).filter(
                models.PurchaseOrder.account_id == ACCOUNT_ID,
                models.PurchaseOrder.status == "completed",
                models.PurchaseOrder.payment_status == "unpaid"
            ).scalar() or Decimal('0')
            expense_payable = db.query(sqlfunc.sum(models.Expense.amount_l1)).filter(
                models.Expense.account_id == ACCOUNT_ID,
                models.Expense.payment_status == "unpaid"
            ).scalar() or Decimal('0')
            db.close()
        finally:
            pass

        expected_payable = Decimal(str(po_payable)) + Decimal(str(expense_payable))
        # 容差 0.01
        assert abs(accounts_payable - expected_payable) <= Decimal('0.01'), \
            f"应付账款双重计算: 报表={accounts_payable}, 单一真相源(采购+费用)={expected_payable}, " \
            f"差额={accounts_payable - expected_payable}（可能含固定资产或存货的重复计算）"

    def test_balance_sheet_opening_receivable_inventory(self, client, seed_opening_balance):
        """期初应收账款和存货加到期末值（不丢失期初资产）"""
        from database import SessionLocal
        import models

        db = SessionLocal()
        try:
            ob = db.query(models.OpeningBalance).filter(
                models.OpeningBalance.account_id == ACCOUNT_ID
            ).order_by(models.OpeningBalance.date_l1.desc()).first()
            assert ob is not None, "seed_opening_balance fixture should have created data"
            opening_ar = Decimal(str(ob.accounts_receivable_l1 or 0))
            opening_inv = Decimal(str(ob.inventory_value_l1 or 0))
        finally:
            db.close()

        assert opening_ar > 0 or opening_inv > 0, "seed_opening_balance fixture should have AR/inventory > 0"

        resp = client.get("/api/financial-reports/balance-sheet",
                         params={"date": "2026-12-31"},
                         headers=HEADERS)
        assert resp.status_code == 200, f"资产负债表接口返回 {resp.status_code}: {resp.text}"
        data = resp.json()
        # 期末应收 ≥ 期初应收（至少包含期初部分）
        assert Decimal(str(data["accounts_receivable"])) >= opening_ar - Decimal('0.01'), \
            f"期末应收{data['accounts_receivable']} < 期初应收{opening_ar}，期初应收丢失"
        # 期末存货 ≥ 期初存货
        assert Decimal(str(data["inventory"])) >= opening_inv - Decimal('0.01'), \
            f"期末存货{data['inventory']} < 期初存货{opening_inv}，期初存货丢失"


# ═══════════════════════════════════════════════════════════════
# 2. 利润表计算校验
# ═══════════════════════════════════════════════════════════════
class TestIncomeStatementCalculation:
    """利润表计算: 净利润 = 利润总额 - 所得税费用"""

    def test_income_statement_structure(self, client):
        """利润表接口 200 + 关键字段齐（#122 钉真实键：收入/成本/毛利/净利润）"""
        resp = client.get("/api/financial-reports/income-statement",
                         params={"start_date": "2026-04-01", "end_date": "2026-06-30"},
                         headers=HEADERS)
        assert resp.status_code == 200, f"利润表接口失败: {resp.text}"
        data = resp.json()
        expected_fields = ["revenue", "cost_of_goods_sold", "gross_profit", "net_profit"]
        for field in expected_fields:
            assert field in data, f"利润表缺少{field}字段"


# ═══════════════════════════════════════════════════════════════
# 3. 增值税计算校验
# ═══════════════════════════════════════════════════════════════
class TestVATCalculation:
    """增值税计算: 应纳增值税 = 销项税额 - 进项税额"""

    @pytest.mark.parametrize(
        "quarter,expected_fields",
        [
            (1, ["output_tax_l1", "input_tax_l1"]),
            (2, ["output_tax_l1", "input_tax_l1", "tax_payable"]),
        ],
        ids=["q1结构", "q2结构"],
    )
    def test_vat_report_structure(self, client, quarter, expected_fields):
        """增值税报表结构验证（按原用例各自钉住的字段宽度保留）"""
        resp = client.get("/api/tax-report",
                         params={"year": 2026, "quarter": quarter},
                         headers=HEADERS)
        assert resp.status_code == 200, f"增值税报表接口失败: {resp.text}"
        data = resp.json()

        for field in expected_fields:
            assert field in data, f"增值税报表缺少{field}字段"

    def test_vat_calculation_q2(self, client):
        """Q2增值税计算校验"""
        resp = client.get("/api/tax-report",
                         params={"year": 2026, "quarter": 2},
                         headers=HEADERS)
        assert resp.status_code == 200, f"增值税报表接口失败: {resp.text}"
        data = resp.json()
        
        # 验证增值税计算逻辑
        output_tax_l1 = Decimal(str(data.get("output_tax_l1", 0)))
        input_tax_l1 = Decimal(str(data.get("input_tax_l1", 0)))
        payable = Decimal(str(data.get("tax_payable", 0)))
        
        # 小规模纳税人: 应纳增值税 = 不含税销售额 × 征收率
        # 一般纳税人: 应纳增值税 = 销项税额 - 进项税额
        # 从 DB 查询纳税人类型（避免模块级 DB 访问）
        _tdb = SessionLocal()
        _tacc = _tdb.query(Account).first()
        _tp = _tacc.taxpayer_type_l3 if _tacc else "small_scale"
        _tdb.close()
        # 双身份分别校验（分支断言全覆盖，见 #120 H-5）
        if _tp == "general":
            expected_payable = max(output_tax_l1 - input_tax_l1, Decimal('0'))
            assert abs(payable - expected_payable) <= Decimal('0.01'), \
                f"增值税计算错误: 预期{expected_payable}, 实际{payable}"
        else:
            # 小规模无进项抵扣：应纳税额应等于销项税额
            assert abs(payable - output_tax_l1) <= Decimal('0.01'), \
                f"小规模增值税计算错误: 预期{output_tax_l1}, 实际{payable}"


# ═══════════════════════════════════════════════════════════════
# 4. 所得税计算校验
# ═══════════════════════════════════════════════════════════════
class TestIncomeTaxCalculation:
    """所得税计算: 应纳税额 = 利润总额 × 税率"""

    def test_income_tax_small_micro_enterprise(self, client):
        """小微企业所得税优惠政策验证"""
        resp = client.get("/api/income-tax-report",
                         params={"year": 2026, "quarter": 2},
                         headers=HEADERS)
        assert resp.status_code == 200, f"所得税报表接口失败: {resp.text}"
        data = resp.json()
        
        # 三个字段都必须存在：`.get(k, 默认值)` 会让缺字段直接走默认值而绿
        for key in ("taxable_income", "tax_amount", "tax_rate"):
            assert key in data, f"所得税报表缺少 {key}"

        taxable_income = Decimal(str(data["taxable_income"]))
        tax_amount = Decimal(str(data["tax_amount"]))
        tax_rate = Decimal(str(data["tax_rate"]))

        # 现行政策只有 5%（小微优惠）与 25%（一般）两档，0.15 无对应
        assert tax_rate in (Decimal('0.05'), Decimal('0.25')), \
            f"所得税税率异常: {tax_rate}"
        # 应纳 = 应纳税所得额 × 税率（取到分）
        assert tax_amount == (taxable_income * tax_rate).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP), \
            f"应纳 {tax_amount} ≠ {taxable_income} × {tax_rate}"

    def test_income_tax_report_structure(self, client):
        """所得税报表接口 200 + 关键字段齐（含原恒等式用例钉住的 total_revenue_l1/tax_amount）"""
        resp = client.get("/api/income-tax-report",
                         params={"year": 2026, "quarter": 2},
                         headers=HEADERS)
        assert resp.status_code == 200, f"所得税报表接口失败: {resp.text}"
        data = resp.json()

        # 验证报表字段
        expected_fields = ["total_revenue_l1", "total_cost", "taxable_income", "tax_amount"]
        for field in expected_fields:
            assert field in data, f"所得税报表缺少{field}字段"


# ═══════════════════════════════════════════════════════════════
# 5. 发票金额计算校验
# ═══════════════════════════════════════════════════════════════
class TestInvoiceAmountCalculation:
    """发票金额计算: 不含税金额 = 含税金额 ÷ (1 + 税率)"""
    _inv_counter = 0

    def test_invoice_amount_calculation_13_percent(self, client):
        """13%税率发票金额计算"""
        TestInvoiceAmountCalculation._inv_counter += 1
        unique_no = f"TEST-INV-13PCT-{uuid.uuid4().hex}-{TestInvoiceAmountCalculation._inv_counter}"
        pid = ensure_test_product(ACCOUNT_ID)
        resp = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": unique_no,
            "direction": "in",
            "invoice_type": "special",
            "amount_with_tax": "11300.00",
            "tax_rate": "0.13",
            "tax_amount": "1300.00",
            "counterparty_name": "测试供应商",
            "seller_name": "测试供应商",
            "buyer_name": "本公司",
            "issue_date": "2026-06-20",
            "business_date": "2026-06-20",
            "purchase_order_action": "auto_create",
            "payment_method": "company",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "10000.00", "tax_rate": "0.13"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"创建发票失败: {resp.text}"
        data = extract_data(resp.json())

        # 验证计算: 不含税金额 = 11300 ÷ 1.13 = 10000
        for _key in ("amount_without_tax", "tax_amount", "amount_with_tax"):
            assert _key in data, f"缺少 {_key}"
        amount_without_tax = Decimal(str(data["amount_without_tax"]))
        tax_amount = Decimal(str(data["tax_amount"]))
        amount_with_tax = Decimal(str(data["amount_with_tax"]))
        
        assert abs(amount_without_tax - Decimal('10000.00')) <= Decimal('0.01'), \
            f"不含税金额计算错误: 预期10000, 实际{amount_without_tax}"
        assert abs(tax_amount - Decimal('1300.00')) <= Decimal('0.01'), \
            f"税额计算错误: 预期1300, 实际{tax_amount}"
        assert abs(amount_with_tax - Decimal('11300.00')) <= Decimal('0.01'), \
            f"含税金额计算错误: 预期11300, 实际{amount_with_tax}"

    def test_invoice_amount_calculation_1_percent(self, client):
        """1%征收率发票金额计算"""
        TestInvoiceAmountCalculation._inv_counter += 1
        unique_no = f"TEST-INV-1PCT-{uuid.uuid4().hex}-{TestInvoiceAmountCalculation._inv_counter}"
        pid = ensure_test_product(ACCOUNT_ID)
        resp = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": unique_no,
            "direction": "out",
            "invoice_type": "ordinary",
            "amount_with_tax": "10100.00",
            "tax_rate": "0.01",
            "tax_amount": "100.00",
            "counterparty_name": "测试客户",
            "seller_name": "本公司",
            "buyer_name": "测试客户",
            "issue_date": "2026-06-20",
            "business_date": "2026-06-20",
            "sale_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "10000.00", "tax_rate": "0.01"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"创建发票失败: {resp.text}"
        data = extract_data(resp.json())
        assert data.get("related_order_type") == "sale_order", "销项发票应生成销售单"

        # 验证计算: 不含税金额 = 10100 ÷ 1.01 = 10000
        amount_without_tax = Decimal(str(data.get("amount_without_tax", 0)))
        tax_amount = Decimal(str(data.get("tax_amount", 0)))
        
        assert abs(amount_without_tax - Decimal('10000.00')) <= Decimal('0.01'), \
            f"不含税金额计算错误: 预期10000, 实际{amount_without_tax}"
        assert abs(tax_amount - Decimal('100.00')) <= Decimal('0.01'), \
            f"税额计算错误: 预期100, 实际{tax_amount}"

    def test_invoice_amount_balance(self, client):
        """发票金额平衡校验: 含税金额 = 不含税金额 + 税额"""
        resp = client.get("/api/invoices", headers=HEADERS)
        assert resp.status_code == 200, f"查询发票失败: {resp.text}"
        data = resp.json()
        
        items = data.get("items", [])
        for inv in items[:10]:  # 检查前10张发票
            for _key in ("amount_without_tax", "tax_amount", "amount_with_tax"):
                assert _key in inv, f"缺少 {_key}"
            amount_without_tax = Decimal(str(inv["amount_without_tax"]))
            tax_amount = Decimal(str(inv["tax_amount"]))
            amount_with_tax = Decimal(str(inv["amount_with_tax"]))
            
            diff = abs(amount_with_tax - (amount_without_tax + tax_amount))
            assert diff <= Decimal('0.01'), \
                f"发票{inv.get('invoice_no')}金额不平衡: {amount_without_tax} + {tax_amount} ≠ {amount_with_tax}"


# ═══════════════════════════════════════════════════════════════
# 6. 固定资产折旧计算校验
# ═══════════════════════════════════════════════════════════════
class TestFixedAssetDepreciation:
    """固定资产折旧计算: 年限平均法"""

    def test_straight_line_depreciation(self, client):
        """年限平均法折旧计算验证"""
        import time
        unique_code = f"FA-DEPR-TEST-{int(time.time())}"
        # 创建固定资产: 原值10000, 残值率5%, 使用寿命3年(36个月)
        resp = client.post("/api/fixed-assets", json={
            "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": unique_code,
            "name": "折旧测试设备",
            "category": "电子设备",
            "original_value": 10000.00,
            "salvage_rate": 0.05,
            "useful_life": 36,
            "start_date": "2026-01-01",
            "depreciation_method": "年限平均法"
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"创建固定资产失败: {resp.text}"
        
        # 验证折旧计算
        # 月折旧额 = (10000 - 10000×5%) ÷ 36 = 9500 ÷ 36 = 263.89
        # 6个月累计折旧 = 263.89 × 6 = 1583.34
        
        resp = client.get("/api/fixed-assets", headers=HEADERS)
        assert resp.status_code == 200, f"查询固定资产失败: {resp.text}"
        data = resp.json()
        
        assets = data.get("items", data) if isinstance(data, dict) else data
        test_asset = None
        for asset in (assets if isinstance(assets, list) else []):
            if asset.get("asset_code", "").startswith("FA-DEPR-TEST"):
                test_asset = asset
                break
        
        assert test_asset, "折旧测试场景应存在资产数据"
        original_value = Decimal(str(test_asset.get("original_value", 0)))
        salvage_rate = Decimal(str(test_asset.get("salvage_rate", 0.05)))
        useful_life = int(test_asset.get("useful_life", 36))

        # 年限平均法：月折旧额 = (原值 − 残值) ÷ 使用寿命（月），ROUND_HALF_UP 到分
        expected_monthly = ((original_value * (Decimal("1") - salvage_rate))
                            / useful_life).quantize(Decimal("0.01"),
                                                    rounding=ROUND_HALF_UP)
        # 10000 × (1−5%) ÷ 36 = 263.89
        assert expected_monthly == Decimal("263.89"), expected_monthly

        # 真实折旧额必须被断言：资产引擎给出的月折旧额要等于上面的口径
        from cost_engine import straight_line_depreciation
        actual_monthly = straight_line_depreciation(
            original_value, useful_life, Decimal("0"), salvage_rate)
        assert actual_monthly == expected_monthly, (
            f"月折旧额不符：引擎 {actual_monthly} ≠ 期望 {expected_monthly}")

        # 残值率合理区间
        assert salvage_rate >= Decimal('0') and salvage_rate <= Decimal('0.10'), \
            f"残值率不合理: {salvage_rate}"


# ═══════════════════════════════════════════════════════════════
# 7. 双口径计算校验
# ═══════════════════════════════════════════════════════════════
class TestAccountingCaliberCalculation:
    """企业所得税报表：会计准则口径校验"""

    def test_income_tax_uses_income_statement(self, client):
        """所得税报表数据取自利润表（会计准则口径）。

        原正文只查 4 个键存在，等于没验证「取自利润表」——键在但值来自别处也绿。
        这里同时取利润表，逐字段对账，才真的钉住同源。
        """
        resp = client.get("/api/income-tax-report",
                         params={"year": 2026, "quarter": 2},
                         headers=HEADERS)
        assert resp.status_code == 200, f"所得税报表失败: {resp.text}"
        data = resp.json()

        # 核心字段来自利润表
        assert "total_revenue_l1" in data, "所得税报表缺少营业收入"
        assert "total_cost" in data, "所得税报表缺少营业成本"
        assert "gross_profit" in data, "所得税报表缺少利润总额"
        assert "taxable_income" in data, "所得税报表缺少应纳税所得额"

        # 同源对账：同期间取利润表，收入与成本必须逐分相等
        is_resp = client.get("/api/financial-reports/income-statement",
                             params={"start_date": "2026-04-01",
                                     "end_date": "2026-06-30"},
                             headers=HEADERS)
        assert is_resp.status_code == 200, is_resp.text
        is_data = is_resp.json()
        assert round2(Decimal(str(data["total_revenue_l1"]))) == \
            round2(Decimal(str(is_data["revenue"]))), \
            f"所得税收入 {data['total_revenue_l1']} ≠ 利润表收入 {is_data['revenue']}"
        assert round2(Decimal(str(data["total_cost"]))) == \
            round2(Decimal(str(is_data["cost_of_goods_sold"]))), \
            f"所得税成本 {data['total_cost']} ≠ 利润表成本 {is_data['cost_of_goods_sold']}"


# ═══════════════════════════════════════════════════════════════
# 8. 会计恒等式综合校验
# ═══════════════════════════════════════════════════════════════
class TestAccountingEquations:
    """会计恒等式综合校验"""

    @pytest.mark.parametrize(
        "path,params,expected_key,label",
        [
            ("/api/financial-reports/balance-sheet", {"date": "2026-06-30"},
             "total_assets", "资产负债表"),
            ("/api/financial-reports/income-statement",
             {"start_date": "2026-04-01", "end_date": "2026-06-30"},
             "revenue", "利润表"),
            ("/api/cash-flows/statement",
             {"start_date": "2026-01-01", "end_date": "2026-06-30"},
             "operating_activities", "现金流量表"),
        ],
        ids=["资产负债表", "利润表", "现金流量表"],
    )
    def test_report_accessible(self, client, path, params, expected_key, label):
        """三大报表可访问且关键键存在"""
        resp = client.get(path, params=params, headers=HEADERS)
        assert resp.status_code == 200, f"{label}接口异常: {resp.text}"
        assert expected_key in resp.json()

    def test_accounting_check_endpoints(self, client):
        """会计校验接口可达性。

        旧版把 {year, quarter} 一组参数喂给 4 个端点再断言 in (200, 422)：
        balance-sheet 要 date、income-statement 要 start_date/end_date，
        这两条永远 422 被宽容断言吞掉——接口从 200 退化成 500 之外的一切
        都测不出来（#201 假绿清理）。改为逐端点按其真实契约传参并钉 200。
        """
        probes = [
            ("/api/financial-reports/balance-sheet", {"date": "2026-06-30"}),
            ("/api/financial-reports/income-statement",
             {"start_date": "2026-04-01", "end_date": "2026-06-30"}),
            ("/api/tax-report", {"year": 2026, "quarter": 2}),
            ("/api/income-tax-report", {"year": 2026}),
        ]

        for endpoint, params in probes:
            resp = client.get(endpoint, params=params, headers=HEADERS)
            assert resp.status_code == 200, (
                f"会计校验接口{endpoint}不可访问: {resp.status_code} {resp.text[:300]}"
            )


# ═══════════════════════════════════════════════════════════════
# 9. 科目余额合理性校验
# ═══════════════════════════════════════════════════════════════
class TestAccountBalanceReasonableness:
    """科目余额合理性校验"""

    def test_no_negative_inventory(self, client):
        """库存不应为负数"""
        resp = client.get("/api/inventory",
                         params={"page": 1, "page_size": 500},
                         headers=HEADERS)
        assert resp.status_code == 200, f"查询库存失败: {resp.text}"
        data = resp.json()
        
        items = data.get("items", [])
        for item in items:
            # 字段必须存在：`.get(k, 0)` 下缺字段时 0 >= 0 直接通过，
            # 「非负」这条判据对缺值无效
            assert "quantity" in item, item
            quantity = item["quantity"]
            assert quantity >= 0, f"库存为负数: 商品{item.get('product_id')} 数量{quantity}"

    def test_no_negative_accounts_receivable(self, client):
        """应收账款不应为负数"""
        resp = client.get("/api/financial-reports/balance-sheet",
                         params={"date": "2026-06-30"},
                         headers=HEADERS)
        assert resp.status_code == 200, f"资产负债表接口失败: {resp.text}"
        data = resp.json()
        assert "accounts_receivable" in data, "资产负债表缺少 accounts_receivable"
        ar = Decimal(str(data["accounts_receivable"]))
        assert ar >= 0, f"应收账款为负数: {ar}"

    def test_fixed_assets_net_value(self, client):
        """固定资产净值不应为负数"""
        resp = client.get("/api/fixed-assets", headers=HEADERS)
        assert resp.status_code == 200, f"查询固定资产失败: {resp.text}"
        data = resp.json()
        
        assets = data.get("items", data) if isinstance(data, dict) else data
        for asset in (assets if isinstance(assets, list) else []):
            original = Decimal(str(asset.get("original_value", 0)))
            depreciation = Decimal(str(asset.get("accumulated_depreciation", 0)))
            net_value = original - depreciation
            assert net_value >= 0, \
                f"固定资产净值为负: {asset.get('name')} 原值{original} 折旧{depreciation}"


# ═══════════════════════════════════════════════════════════════
# 10. 业务规则合规性校验
# ═══════════════════════════════════════════════════════════════
class TestBusinessRuleCompliance:
    """业务规则合规性校验"""

    @pytest.fixture(autouse=True)
    def _seed_for_inspection(self, client):
        """巡检类需要真实数据：列表为空时循环零次执行，等于零断言。"""
        _seed_inspection_data(client)

    def test_payment_status_consistency(self, client):
        """支付状态一致性校验"""
        # 查询采购单
        resp = client.get("/api/purchases", headers=HEADERS)
        assert resp.status_code == 200, f"查询采购单失败: {resp.text}"
        data = resp.json()
        
        items = data.get("items", [])
        for order in items[:10]:  # 检查前10个订单
            status = order.get("status")
            payment_status = order.get("payment_status")
            
            # 已取消的订单不应有已支付状态
            if status == "cancelled":
                assert payment_status != "paid", \
                    f"已取消订单{order.get('order_no')}仍为已支付状态"

    def test_order_amount_positive(self, client):
        """订单金额应为正数"""
        resp = client.get("/api/sales", headers=HEADERS)
        assert resp.status_code == 200, f"查询销售单失败: {resp.text}"
        data = resp.json()
        
        items = data.get("items", [])
        for order in items[:10]:
            total_price = Decimal(str(order.get("total_price", 0)))
            assert total_price >= 0, \
                f"销售单金额为负: {order.get('order_no')} 金额{total_price}"

    def test_expense_categories_valid(self, client):
        """费用类别应有效"""
        resp = client.get("/api/expenses", headers=HEADERS)
        assert resp.status_code == 200, f"查询费用失败: {resp.text}"
        data = resp.json()
        
        valid_categories = ["房租", "水电", "工资", "材料", "办公用品", 
                           "运费", "维修", "税金及附加", "所得税", "其他"]
        
        items = data.get("items", [])
        for expense in items[:10]:
            category = expense.get("category")
            # 允许自定义类别，但不应为空
            assert category, f"费用类别为空: {expense.get('id')}"


# ═══════════════════════════════════════════════════════════════
# 11. 税务合规性校验
# ═══════════════════════════════════════════════════════════════
class TestTaxCompliance:
    """税务合规性校验"""

    @pytest.fixture(autouse=True)
    def _seed_for_inspection(self, client):
        """巡检类需要真实数据：列表为空时循环零次执行，等于零断言。"""
        _seed_inspection_data(client)

    def test_vat_tax_rate_valid(self, client):
        """增值税税率有效性校验"""
        resp = client.get("/api/invoices", headers=HEADERS)
        assert resp.status_code == 200, f"查询发票失败: {resp.text}"
        data = resp.json()
        
        valid_rates = [Decimal('0.13'), Decimal('0.09'), Decimal('0.06'), 
                      Decimal('0.03'), Decimal('0.01'), Decimal('0')]
        
        items = data.get("items", [])
        for inv in items[:10]:
            tax_rate = Decimal(str(inv.get("tax_rate", 0)))
            # 允许特殊税率，但应在合理范围内
            assert tax_rate >= Decimal('0') and tax_rate <= Decimal('0.20'), \
                f"发票税率异常: {inv.get('invoice_no')} 税率{tax_rate}"

    def test_invoice_direction_valid(self, client):
        """发票方向有效性校验"""
        resp = client.get("/api/invoices", headers=HEADERS)
        assert resp.status_code == 200, f"查询发票失败: {resp.text}"
        data = resp.json()
        
        items = data.get("items", [])
        for inv in items[:10]:
            direction = inv.get("direction")
            assert direction in ["in", "out"], \
                f"发票方向无效: {inv.get('invoice_no')} 方向{direction}"

    def test_certification_status_valid(self, client):
        """发票认证状态有效性校验"""
        resp = client.get("/api/invoices", headers=HEADERS)
        assert resp.status_code == 200, f"查询发票失败: {resp.text}"
        data = resp.json()
        
        valid_statuses = ["pending", "certified", "n_a"]
        
        items = data.get("items", [])
        for inv in items[:10]:
            status = inv.get("certification_status")
            assert status in valid_statuses, \
                f"发票认证状态无效: {inv.get('invoice_no')} 状态{status}"

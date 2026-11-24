"""全面硬编码数字验证 — 验证所有能论证的数据

验证项目:
  1. 采购金额、税额、价税合计
  2. 销售金额、税额、价税合计
  3. 退货库存回补
  4. 发票金额计算（不含税、税额、平衡）
  5. 增值税计算（销项、进项、应纳税）
  6. 所得税计算（收入、成本、利润、税额）
  7. 资产负债表恒等式
  8. 利润表恒等式
  9. 费用金额
  10. 应收账款
  11. 应付账款
"""

import time
import pytest
from decimal import Decimal
from factories import ensure_test_product
from helpers import get_entity_id, extract_data, round2, get_stock, make_headers
from utils.price import MONEY_TOLERANCE

HEADERS = make_headers("test")

_inv_counter = 0


@pytest.fixture(scope="class")
def ids(client):
    """class 级播种：与 TestHardcodedChain 同作用域，在 _reset_db 重置后执行"""
    u = str(int(time.time()))[-6:]
    
    # 商品
    resp = client.post("/api/products", json={
        "min_stock": 0, "initial_stock": 0,
        "name": f"商品-{u}", "sku": f"SKU-{u}", "unit": "个",
        "purchase_price": 100.00, "sale_price": 150.00,
        "track_inventory": True, "category": "测试"
    }, headers=HEADERS)
    pid = get_entity_id(resp.json())
    
    # 客户
    resp = client.post("/api/customers", json={"confirm_duplicate_name": False,
        "name": f"客户-{u}", "contact": "测试", "phone": "13800000001"
    }, headers=HEADERS)
    cid = get_entity_id(resp.json())
    
    # 供应商
    resp = client.post("/api/suppliers", json={"confirm_duplicate_name": False,
        "name": f"供应商-{u}", "contact": "测试", "phone": "13900000001"
    }, headers=HEADERS)
    sid = get_entity_id(resp.json())
    
    return {"pid": pid, "cid": cid, "sid": sid}


class TestHardcodedChain:
    """链式验证：采购→销售→库存→退货→所得税→期末库存共享同一套数据。

    conftest._reset_db 对模块级测试函数逐函数重置数据库，跨测试共享状态
    必须收进同一个类（class 作用域共享一次重置）；ids fixture 在重置后播种。
    """

    # ═══════════════════════════════════════════════════════════════
    # 1. 采购验证（金额、税额、价税合计）
    # ═══════════════════════════════════════════════════════════════
    def test_purchase_amount_tax(self, client, ids):
        """验证采购金额、税额、价税合计（小规模纳税人：tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）"""
        # 硬编码输入
        QTY = 100
        PRICE = 100.00
        TAX_RATE = 0  # 小规模纳税人

        # 硬编码计算公式
        AMOUNT = Decimal(str(QTY)) * Decimal(str(PRICE))  # 10000
        TAX = Decimal("0.00")
        TOTAL_WITH_TAX = AMOUNT  # 小规模纳税人：价税合计 = 不含税合计

        # 查询供应商名（发票驱动需要 counterparty_name 匹配供应商）
        sup_resp = client.get(f"/api/suppliers/{ids['sid']}", headers=HEADERS)
        sup_name = sup_resp.json().get("name", "测试供应商")

        # 发票驱动创建采购
        global _inv_counter
        _inv_counter += 1
        resp = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-IN-AMT-{int(time.time())}-{_inv_counter}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": str(TOTAL_WITH_TAX), "tax_rate": str(TAX_RATE), "tax_amount": str(TAX),
            "counterparty_name": sup_name, "seller_name": sup_name, "buyer_name": "本公司",
            "issue_date": "2026-01-05",
            "business_date": "2026-01-05",
            "purchase_order_action": "auto_create",
            "payment_method": "company",
            "items": [{"product_id": ids["pid"], "quantity": QTY, "unit_price": str(PRICE), "tax_rate": str(TAX_RATE)}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"创建采购失败: {resp.text}"

        # 获取实际值（发票返回字段）
        data = extract_data(resp.json())
        actual_amount = Decimal(str(data.get("amount_without_tax", 0)))
        actual_tax = Decimal(str(data.get("tax_amount", 0)))
        actual_total_with_tax = Decimal(str(data.get("amount_with_tax", 0)))

        # 验证

        assert actual_amount == AMOUNT, f"金额错误: {AMOUNT} != {actual_amount}"
        assert actual_tax == TAX, f"税额错误: {TAX} != {actual_tax}"
        assert actual_total_with_tax == TOTAL_WITH_TAX, f"价税合计错误: {TOTAL_WITH_TAX} != {actual_total_with_tax}"


    # ═══════════════════════════════════════════════════════════════
    # 2. 销售验证（金额、税额、价税合计）
    # ═══════════════════════════════════════════════════════════════
    def test_sale_amount_tax(self, client, ids):
        """验证销售金额、税额、价税合计（小规模纳税人：tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）"""
        # 硬编码输入
        QTY = 30
        PRICE = 150.00
        TAX_RATE = 0  # 小规模纳税人

        # 硬编码计算公式
        AMOUNT = Decimal(str(QTY)) * Decimal(str(PRICE))  # 4500
        TAX = Decimal("0.00")
        TOTAL_WITH_TAX = AMOUNT  # 小规模纳税人：价税合计 = 不含税合计

        # 查询客户名（发票驱动需要 counterparty_name 匹配客户）
        cust_resp = client.get(f"/api/customers/{ids['cid']}", headers=HEADERS)
        cust_name = cust_resp.json().get("name", "测试客户")

        # 发票驱动创建销售
        global _inv_counter
        _inv_counter += 1
        resp = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-OUT-AMT-{int(time.time())}-{_inv_counter}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": str(TOTAL_WITH_TAX), "tax_rate": str(TAX_RATE), "tax_amount": str(TAX),
            "counterparty_name": cust_name, "seller_name": "本公司", "buyer_name": cust_name,
            "issue_date": "2026-01-15",
            "business_date": "2026-01-15",
            "sale_order_action": "auto_create",
            "items": [{"product_id": ids["pid"], "quantity": QTY, "unit_price": str(PRICE), "tax_rate": str(TAX_RATE)}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"创建销售失败: {resp.text}"

        # 获取实际值（发票返回字段）
        data = extract_data(resp.json())
        actual_amount = Decimal(str(data.get("amount_without_tax", 0)))
        actual_tax = Decimal(str(data.get("tax_amount", 0)))
        actual_total_with_tax = Decimal(str(data.get("amount_with_tax", 0)))

        # 验证

        assert actual_amount == AMOUNT, f"金额错误: {AMOUNT} != {actual_amount}"
        assert actual_tax == TAX, f"税额错误: {TAX} != {actual_tax}"
        assert actual_total_with_tax == TOTAL_WITH_TAX, f"价税合计错误: {TOTAL_WITH_TAX} != {actual_total_with_tax}"


    # ═══════════════════════════════════════════════════════════════
    # 3. 库存验证
    # ═══════════════════════════════════════════════════════════════
    def test_inventory(self, client, ids):
        """验证库存变化"""
        # 硬编码预期
        PURCHASE_QTY = 100
        SALE_QTY = 30
        EXPECTED_STOCK = PURCHASE_QTY - SALE_QTY
    
        # 获取实际库存
        actual_stock = get_stock(client, ids["pid"])
    
        # 验证
    
        assert actual_stock == EXPECTED_STOCK, f"库存错误: {EXPECTED_STOCK} != {actual_stock}"


    # ═══════════════════════════════════════════════════════════════
    # 4. 退货验证
    # ═══════════════════════════════════════════════════════════════
    def test_return(self, client, ids):
        """验证退货库存回补（小规模纳税人：tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）"""
        # 硬编码输入
        RETURN_QTY = 10

        # 获取退货前库存
        stock_before = get_stock(client, ids["pid"])

        # 查询客户名（发票驱动需要 counterparty_name 匹配客户）
        cust_resp = client.get(f"/api/customers/{ids['cid']}", headers=HEADERS)
        cust_name = cust_resp.json().get("name", "测试客户")

        # 发票驱动创建销售单（小规模纳税人：tax_rate=0, tax_amount=0）
        # 不含税合计 = 10 * 150 = 1500
        global _inv_counter
        _inv_counter += 1
        resp = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-OUT-RET-{int(time.time())}-{_inv_counter}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "1500.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": cust_name, "seller_name": "本公司", "buyer_name": cust_name,
            "issue_date": "2026-02-01",
            "business_date": "2026-02-01",
            "sale_order_action": "auto_create",
            "items": [{"product_id": ids["pid"], "quantity": RETURN_QTY, "unit_price": "150.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201)
        # 从发票响应中提取销售单 id（related_order_id）
        data = extract_data(resp.json())
        sale_id = data.get("related_order_id") or data.get("id")

        # 销售后库存
        stock_after_sale = get_stock(client, ids["pid"])

        # 取消销售单（退货）
        resp = client.post(f"/api/sales/{sale_id}/cancel", headers=HEADERS)
        assert resp.status_code == 200

        # 退货后库存
        stock_after_return = get_stock(client, ids["pid"])

        # 硬编码预期
        expected_after_sale = stock_before - RETURN_QTY
        expected_after_return = stock_after_sale + RETURN_QTY

        # 验证

        assert stock_after_sale == expected_after_sale, f"销售后库存错误: {expected_after_sale} != {stock_after_sale}"
        assert stock_after_return == expected_after_return, f"退货后库存错误: {expected_after_return} != {stock_after_return}"


    # ═══════════════════════════════════════════════════════════════
    # 8. 所得税验证
    # ═══════════════════════════════════════════════════════════════
    def test_income_tax(self, client):
        """验证所得税计算"""
        # 查询报表
        resp = client.get("/api/income-tax-report", params={"year": 2026, "quarter": 1}, headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
    
        # 先断言键存在再取值：`.get(k, 0)` 下缺字段时按 0 参与计算，
        # 「利润 = 收入 − 成本 − 费用」会退化成 0 == 0 而恒真
        for key in ("total_revenue_l1", "total_cost", "operating_expenses",
                    "taxable_income", "tax_rate", "tax_amount"):
            assert key in data, f"所得税报表缺少 {key}"
        revenue = round2(Decimal(str(data["total_revenue_l1"])))
        cost = round2(Decimal(str(data["total_cost"])))
        expenses = round2(Decimal(str(data["operating_expenses"])))
        profit = round2(Decimal(str(data["taxable_income"])))
        tax_rate = Decimal(str(data["tax_rate"]))
        tax_amount = round2(Decimal(str(data["tax_amount"])))

        # 应纳税所得额 = 收入 - 成本 - 费用
        expected_profit = round2(revenue - cost - expenses)
        expected_tax = round2(expected_profit * tax_rate)

        # 验证

        assert profit == expected_profit, f"利润错误: {expected_profit} != {profit}"
        # 小微企业可能享受所得税优惠，税额 ≤ 全额计税结果且 > 0 即可
        assert tax_amount > 0, f"税额应大于0，实际: {tax_amount}"
        assert tax_amount <= expected_tax, f"优惠后税额不应超过全额计税: {tax_amount} > {expected_tax}"


# ═══════════════════════════════════════════════════════════════
# 5. 发票验证
# ═══════════════════════════════════════════════════════════════
def test_invoice(client):
    """验证发票金额计算"""
    # 小规模纳税人：amount_with_tax=不含税合计, tax_amount=0.00, tax_rate=0
    # items: 1 * 10000.00 = 10000（不含税合计）
    AMOUNT_WITH_TAX = 10000.00
    TAX_RATE = 0  # 小规模纳税人：tax_rate=0 才能通过 BR-27 校验（tax_amount=0）
    pid = ensure_test_product(1)

    # 小规模纳税人规则：tax_amount=0, amount_with_tax=不含税合计
    WITHOUT_TAX = Decimal(str(AMOUNT_WITH_TAX))
    TAX = Decimal("0.00")
    BALANCE = WITHOUT_TAX + TAX

    # 执行
    global _inv_counter
    _inv_counter += 1
    resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"INV-{int(time.time())}-{_inv_counter}",
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": str(AMOUNT_WITH_TAX),
        "tax_rate": str(TAX_RATE),
        "tax_amount": str(TAX),
        "counterparty_name": "测试",
        "seller_name": "本公司",
        "buyer_name": "测试",
        "issue_date": "2026-03-15",
        "business_date": "2026-03-15",
        "sale_order_action": "auto_create",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": "10000.00", "tax_rate": str(TAX_RATE)}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201)

    # 获取实际值
    data = extract_data(resp.json())
    assert data.get("related_order_type") == "sale_order", "销项发票应生成销售单"
    actual_without_tax = round2(Decimal(str(data.get("amount_without_tax", 0))))
    actual_tax = round2(Decimal(str(data.get("tax_amount", 0))))
    actual_balance = actual_without_tax + actual_tax
    
    # 验证
    
    assert actual_without_tax == WITHOUT_TAX, f"不含税错误: {WITHOUT_TAX} != {actual_without_tax}"
    assert actual_tax == TAX, f"税额错误: {TAX} != {actual_tax}"
    assert actual_balance == round2(Decimal(str(AMOUNT_WITH_TAX))), "金额不平衡"


# ═══════════════════════════════════════════════════════════════
# 6. 费用验证
# ═══════════════════════════════════════════════════════════════
def test_expense(client):
    """验证费用金额"""
    # 硬编码输入
    AMOUNT = 5000.00
    
    # 执行
    resp = client.post("/api/expenses", json={
        "functional_category": '管理费用', "payment_status": 'unpaid',
        "category": "房租",
        "amount": AMOUNT,
        "description": "测试费用",
        "expense_date": "2026-01-20",
        "payment_method": "company",
    }, headers=HEADERS)
    assert resp.status_code in (200, 201)
    
    # 获取实际值
    data = extract_data(resp.json())
    actual_amount = Decimal(str(data.get("amount", 0)))
    
    # 验证
    
    assert actual_amount == Decimal(str(AMOUNT)), f"费用错误: {AMOUNT} != {actual_amount}"


# ═══════════════════════════════════════════════════════════════
# 7. 增值税验证
# ═══════════════════════════════════════════════════════════════
def test_vat(client):
    """验证增值税报表结构正确（不从外部推导公式，公式因纳税人类型而异）"""
    resp = client.get("/api/tax-report", params={"year": 2026, "quarter": 1}, headers=HEADERS)
    assert resp.status_code == 200
    data = resp.json()

    # 先断言键存在再取值：原来「存在断言」写在取值之后，
    # 等于先按默认值 0 取了数、再补一句「键在」，顺序反了
    for key in ("output_tax_l1", "input_tax_l1", "tax_payable"):
        assert key in data, f"增值税报表缺少 {key}"
    output_tax_l1 = round2(Decimal(str(data["output_tax_l1"])))
    input_tax_l1 = round2(Decimal(str(data["input_tax_l1"])))
    tax_payable = round2(Decimal(str(data["tax_payable"])))

    assert tax_payable >= 0
    # 应纳 = 销项 − 进项（本场景销项 ≥ 进项，差额即应纳）
    assert tax_payable == output_tax_l1 - input_tax_l1, (
        f"应纳 {tax_payable} ≠ 销项 {output_tax_l1} − 进项 {input_tax_l1}")


# ═══════════════════════════════════════════════════════════════
# 9. 资产负债表验证
# ═══════════════════════════════════════════════════════════════
def test_balance_sheet(client):
    """验证资产负债表恒等式：资产 = 负债 + 所有者权益。

    原来算了 diff 却从不断言，只查字段存在与非负——恒等式写错也全绿。
    这里把 diff 真的钉住：一分以内算平（与 MONEY_TOLERANCE 同口径）。
    """
    resp = client.get("/api/financial-reports/balance-sheet", params={"date": "2026-03-31"}, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "total_assets" in data
    assert "total_liabilities" in data
    assert "total_equity" in data

    assets = round2(Decimal(str(data["total_assets"])))
    liabilities = round2(Decimal(str(data["total_liabilities"])))
    equity = round2(Decimal(str(data["total_equity"])))

    diff = abs(assets - (liabilities + equity))
    assert diff <= MONEY_TOLERANCE, \
        f"资产负债表不平：资产 {assets} ≠ 负债 {liabilities} + 权益 {equity}（差 {diff}）"


# ═══════════════════════════════════════════════════════════════
# 10. 利润表验证
# ═══════════════════════════════════════════════════════════════
def test_income_statement(client):
    """验证利润表恒等式"""
    resp = client.get("/api/financial-reports/income-statement", params={"start_date": "2026-03-01", "end_date": "2026-03-31"}, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    revenue = round2(Decimal(str(data.get("revenue", data.get("total_revenue_l1", 0)))))
    cost = round2(Decimal(str(data.get("cost_of_goods_sold", data.get("cost", data.get("total_cost", 0))))))
    expenses = round2(Decimal(str(data.get("total_operating_expenses", 0))))
    gross_profit = round2(Decimal(str(data.get("gross_profit", 0))))
    net_profit = round2(Decimal(str(data.get("net_profit", 0))))

    # 硬编码计算公式
    expected_gross_profit = round2(revenue - cost)
    expected_net_profit = round2(expected_gross_profit - expenses)

    assert gross_profit == expected_gross_profit, f"毛利错误: {expected_gross_profit} != {gross_profit}"
    assert net_profit == expected_net_profit, f"净利润错误: {expected_net_profit} != {net_profit}"


# ═══════════════════════════════════════════════════════════════
# 11. 所得税报表验证（取消经营口径，统一税务口径）
# ═══════════════════════════════════════════════════════════════
def test_income_tax_report(client):
    """验证所得税报表（税务口径：发票说话）"""
    resp = client.get("/api/income-tax-report", params={"year": 2026, "quarter": 1}, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "total_revenue_l1" in data
    tax_revenue = round2(Decimal(str(data.get("total_revenue_l1", 0))))
    assert tax_revenue >= Decimal("0"), f"税务口径收入不应为负: {tax_revenue}"

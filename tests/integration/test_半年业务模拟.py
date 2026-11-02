"""半年业务模拟测试 — 跨期因果链

时间跨度: 2026年1月 - 2026年6月
业务场景: 小规模纳税人企业，采购、销售、费用、发票按月推进

本文件的主体是「跨期因果链」：后一个月的结果依赖前一个月的写入，
最终落到一个数字级不变量上。已删除的是纯广度扫描型用例（打开某端点
看能否 200，参数还是错的），它们迁往各端点的权威文件——见 #201 Step 3。
税务申报、边界条件、并发、健康检查四类暂留，待 Step 4 一并评估。

不变量声明:
  - I-库存一致性: 六个月净量 = 入库合计 - 出库合计
    （test_inventory_consistency 钉死）
  - I-税务可出表: 增值税/所得税季度报表可生成且含销项税额字段
"""

import time
import pytest
from datetime import datetime, timedelta
from helpers import get_entity_id, extract_data, get_stock, make_headers

HEADERS = make_headers("e2e_test")
UNIQUE = str(int(time.time()))[-6:]

# 时间配置: 模拟2026年1月-6月
START_DATE = datetime(2026, 1, 1)
END_DATE = datetime(2026, 6, 30)


@pytest.fixture(scope="class")
def created_data(client):
    """class 级共享数据：创建基础数据，返回各 ID。

    conftest 的 _reset_db 是 class 级 autouse（每类重建全库），module 级播种
    会被第一个测试类的重置抹掉，所以必须与使用它的类同 scope 并晚于重置执行。
    """
    data = {}

    # 创建客户
    resp = client.post("/api/customers", json={
        "name": f"模拟客户-{UNIQUE}", "contact": "财务部", "phone": f"13800000001{UNIQUE}"
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建客户失败: {resp.text}"
    data["customer_id"] = get_entity_id(resp.json())

    # 创建供应商
    resp = client.post("/api/suppliers", json={
        "name": f"模拟供应商-{UNIQUE}", "contact": "销售部", "phone": f"13800000002{UNIQUE}"
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建供应商失败: {resp.text}"
    data["supplier_id"] = get_entity_id(resp.json())

    # 创建可追踪库存商品
    resp = client.post("/api/products", json={
        "name": f"模拟商品-可追踪-{UNIQUE}", "sku": f"SIM-TRK-{UNIQUE}",
        "unit": "个", "purchase_price": 10.00, "sale_price": 20.00,
        "track_inventory": True, "category": "测试"
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建可追踪商品失败: {resp.text}"
    data["product_track_id"] = get_entity_id(resp.json())

    # 创建不追踪库存商品（服务类）
    resp = client.post("/api/products", json={
        "name": f"模拟服务-不追踪-{UNIQUE}", "sku": f"SIM-SVC-{UNIQUE}",
        "unit": "次", "purchase_price": 50.00, "sale_price": 100.00,
        "track_inventory": False, "category": "服务"
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建不追踪商品失败: {resp.text}"
    data["product_svc_id"] = get_entity_id(resp.json())

    return data


def _generate_monthly_dates(year, month):
    """生成指定月份的业务日期列表（每周2-3个业务日）"""
    dates = []
    start = datetime(year, month, 1)
    if month == 12:
        end = datetime(year + 1, 1, 1) - timedelta(days=1)
    else:
        end = datetime(year, month + 1, 1) - timedelta(days=1)
    
    current = start
    while current <= end:
        # 跳过周末
        if current.weekday() < 5:  # 0-4 是周一到周五
            dates.append(current)
        current += timedelta(days=1)
    
    # 每周选择2-3个业务日
    selected = []
    for i in range(0, len(dates), 7):
        week = dates[i:i+7]
        if len(week) >= 2:
            selected.extend(week[:2])  # 每周前两个工作日
        else:
            selected.extend(week)
    
    return selected


# ═══════════════════════════════════════════════════════════════
# 1. 期初余额设置
# ═══════════════════════════════════════════════════════════════
class TestOpeningBalance:
    """设置2026年期初余额"""

    def test_set_opening_balance(self, client):
        """设置2026年期初余额"""
        resp = client.post("/api/opening-balances", json={
            "date": "2026-01-01",
            "cash_balance": 50000.00,
            "bank_balance": 200000.00,
            "accounts_receivable": 30000.00,
            "inventory_value": 10000.00,
            "fixed_assets_original": 100000.00,
            "accumulated_depreciation": 20000.00,
            "accounts_payable": 15000.00,
            "tax_payable": 5000.00,
            "paid_in_capital": 300000.00,
            "retained_earnings": 50000.00
        }, headers=HEADERS)
        # 允许期初余额已存在的情况
        assert resp.status_code in (200, 201, 409), f"设置期初余额失败: {resp.text}"

    def test_opening_balance_saved(self, client):
        """验证期初余额已保存"""
        resp = client.get("/api/opening-balances", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) > 0, "期初余额未保存"


# ═══════════════════════════════════════════════════════════════
# 2. 月度业务循环测试
# ═══════════════════════════════════════════════════════════════
class TestMonthlyBusinessCycle:
    """模拟1-6月的月度业务循环"""

    def test_january_business(self, client, created_data):
        """1月业务: 采购入库、销售出库、费用支出"""
        pid = created_data["product_track_id"]
        cid = created_data["customer_id"]
        sid = created_data["supplier_id"]
        svc_id = created_data["product_svc_id"]

        # 1月5日: 采购入库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 500*10 + 10*50 = 5000 + 500 = 5500
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-IN-JAN-PUR-{UNIQUE}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "5500.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-01-05", "purchase_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 500, "unit_price": "10.00", "tax_rate": "0"},
                {"product_id": svc_id, "quantity": 10, "unit_price": "50.00", "tax_rate": "0"},
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"1月采购失败: {resp.text}"
        _d = extract_data(resp.json())
        created_data["jan_purchase_id"] = _d.get("related_order_id") or get_entity_id(resp.json())

        # 验证库存增加
        qty = get_stock(client, pid)
        assert qty >= 500, f"1月采购后库存应>=500，实际为{qty}"

        # 1月10日: 销售出库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 100*20 = 2000
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-OUT-JAN-SALE-{UNIQUE}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "2000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-01-10", "sale_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 100, "unit_price": "20.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"1月销售失败: {resp.text}"
        _d = extract_data(resp.json())
        created_data["jan_sale_id"] = _d.get("related_order_id") or get_entity_id(resp.json())

        # 验证库存减少
        qty_after = get_stock(client, pid)
        assert qty_after == qty - 100, f"1月销售后库存应为{qty-100}，实际为{qty_after}"

        # 1月15日: 费用支出
        resp = client.post("/api/expenses", json={
            "category": "房租",
            "amount": 5000.00,
            "description": "1月办公室租金",
            "expense_date": "2026-01-15",
            "payment_method": "company",
            "has_invoice": True,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"1月费用失败: {resp.text}"

        # 1月20日: 录入进项发票
        # 小规模纳税人：amount_with_tax=不含税合计, tax_amount=0.00, tax_rate=0（BR-27）
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"IN-JAN-{UNIQUE}", "direction": "in", "invoice_type": "special",
            "amount_with_tax": "5000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-01-20",
            "purchase_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "5000.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"1月进项发票失败: {resp.text}"

        # 1月25日: 录入销项发票
        # 小规模纳税人：amount_with_tax=不含税合计, tax_amount=0.00, tax_rate=0（BR-27）
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"OUT-JAN-{UNIQUE}", "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "2000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-01-25",
            "sale_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "2000.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"1月销项发票失败: {resp.text}"
        data = extract_data(resp.json())
        assert data["related_order_type"] == "sale_order", "1月销项发票应生成销售单"

    def test_february_business(self, client, created_data):
        """2月业务: 春节后复工，增加采购和销售"""
        pid = created_data["product_track_id"]
        cid = created_data["customer_id"]
        sid = created_data["supplier_id"]

        # 2月3日: 采购入库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 300*10 = 3000
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-IN-FEB-PUR-{UNIQUE}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "3000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-02-03", "purchase_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 300, "unit_price": "10.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"2月采购失败: {resp.text}"

        # 2月10日: 销售出库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 150*20 = 3000
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-OUT-FEB-SALE-{UNIQUE}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "3000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-02-10", "sale_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 150, "unit_price": "20.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"2月销售失败: {resp.text}"

        # 2月15日: 费用支出
        resp = client.post("/api/expenses", json={
            "category": "工资",
            "amount": 15000.00,
            "description": "2月员工工资",
            "expense_date": "2026-02-15",
            "payment_method": "company",
            "has_invoice": False,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"2月工资费用失败: {resp.text}"

    def test_march_business(self, client, created_data):
        """3月业务: 季度末，准备税务申报"""
        pid = created_data["product_track_id"]
        cid = created_data["customer_id"]
        sid = created_data["supplier_id"]

        # 3月5日: 采购入库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 400*10 = 4000
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-IN-MAR-PUR-{UNIQUE}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "4000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-03-05", "purchase_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 400, "unit_price": "10.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"3月采购失败: {resp.text}"

        # 3月10日: 销售出库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 200*20 = 4000
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-OUT-MAR-SALE-{UNIQUE}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "4000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-03-10", "sale_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 200, "unit_price": "20.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"3月销售失败: {resp.text}"

        # 3月15日: 费用支出
        resp = client.post("/api/expenses", json={
            "category": "水电",
            "amount": 1500.00,
            "description": "3月水电费",
            "expense_date": "2026-03-15",
            "payment_method": "company",
            "has_invoice": True,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"3月水电费失败: {resp.text}"

        # 3月20日: 录入进项发票
        # 小规模纳税人：amount_with_tax=不含税合计, tax_amount=0.00, tax_rate=0（BR-27）
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"IN-MAR-{UNIQUE}", "direction": "in", "invoice_type": "special",
            "amount_with_tax": "4000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-03-20",
            "purchase_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "4000.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"3月进项发票失败: {resp.text}"

        # 3月25日: 录入销项发票
        # 小规模纳税人：amount_with_tax=不含税合计, tax_amount=0.00, tax_rate=0（BR-27）
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"OUT-MAR-{UNIQUE}", "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "4000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-03-25",
            "sale_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "4000.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"3月销项发票失败: {resp.text}"
        data = extract_data(resp.json())
        assert data["related_order_type"] == "sale_order", "3月销项发票应生成销售单"

    def test_april_business(self, client, created_data):
        """4月业务: Q2开始，正常业务"""
        pid = created_data["product_track_id"]
        cid = created_data["customer_id"]
        sid = created_data["supplier_id"]

        # 4月5日: 采购入库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 350*10 = 3500
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-IN-APR-PUR-{UNIQUE}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "3500.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-04-05", "purchase_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 350, "unit_price": "10.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"4月采购失败: {resp.text}"

        # 4月10日: 销售出库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 180*20 = 3600
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-OUT-APR-SALE-{UNIQUE}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "3600.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-04-10", "sale_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 180, "unit_price": "20.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"4月销售失败: {resp.text}"

        # 4月15日: 费用支出
        resp = client.post("/api/expenses", json={
            "category": "办公用品",
            "amount": 800.00,
            "description": "4月办公用品采购",
            "expense_date": "2026-04-15",
            "payment_method": "company",
            "has_invoice": True,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"4月办公用品费用失败: {resp.text}"

    def test_may_business(self, client, created_data):
        """5月业务: 正常业务"""
        pid = created_data["product_track_id"]
        cid = created_data["customer_id"]
        sid = created_data["supplier_id"]

        # 5月5日: 采购入库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 300*10 = 3000
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-IN-MAY-PUR-{UNIQUE}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "3000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-05-05", "purchase_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 300, "unit_price": "10.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"5月采购失败: {resp.text}"

        # 5月10日: 销售出库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 160*20 = 3200
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-OUT-MAY-SALE-{UNIQUE}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "3200.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-05-10", "sale_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 160, "unit_price": "20.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"5月销售失败: {resp.text}"

        # 5月15日: 费用支出
        resp = client.post("/api/expenses", json={
            "category": "运费",
            "amount": 1200.00,
            "description": "5月物流费用",
            "expense_date": "2026-05-15",
            "payment_method": "company",
            "has_invoice": True,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"5月运费失败: {resp.text}"

    def test_june_business(self, client, created_data):
        """6月业务: 季度末，准备税务申报"""
        pid = created_data["product_track_id"]
        cid = created_data["customer_id"]
        sid = created_data["supplier_id"]

        # 6月5日: 采购入库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 450*10 = 4500
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-IN-JUN-PUR-{UNIQUE}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "4500.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-06-05", "purchase_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 450, "unit_price": "10.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"6月采购失败: {resp.text}"

        # 6月10日: 销售出库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 220*20 = 4400
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-OUT-JUN-SALE-{UNIQUE}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "4400.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-06-10", "sale_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 220, "unit_price": "20.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"6月销售失败: {resp.text}"

        # 6月15日: 费用支出
        resp = client.post("/api/expenses", json={
            "category": "维修",
            "amount": 2000.00,
            "description": "6月设备维修",
            "expense_date": "2026-06-15",
            "payment_method": "company",
            "has_invoice": True,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"6月维修费失败: {resp.text}"

        # 6月20日: 录入进项发票
        # 小规模纳税人：amount_with_tax=不含税合计, tax_amount=0.00, tax_rate=0（BR-27）
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"IN-JUN-{UNIQUE}", "direction": "in", "invoice_type": "special",
            "amount_with_tax": "5000.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
            "issue_date": "2026-06-20",
            "purchase_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "5000.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"6月进项发票失败: {resp.text}"

        # 6月25日: 录入销项发票
        # 小规模纳税人：amount_with_tax=不含税合计, tax_amount=0.00, tax_rate=0（BR-27）
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"OUT-JUN-{UNIQUE}", "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "4400.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-06-25",
            "sale_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "4400.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"6月销项发票失败: {resp.text}"
        data = extract_data(resp.json())
        assert data["related_order_type"] == "sale_order", "6月销项发票应生成销售单"

    def test_inventory_consistency(self, client, created_data):
        """验证库存一致性: 采购-销售=当前库存（月度循环的收尾断言）"""
        pid = created_data["product_track_id"]

        # 获取当前库存
        qty = get_stock(client, pid)

        # 计算预期库存: 1月采购500 + 2月采购300 + 3月采购400 + 4月采购350 + 5月采购300 + 6月采购450 = 2300
        # 销售: 1月100 + 2月150 + 3月200 + 4月180 + 5月160 + 6月220 = 1010
        # 预期库存: 2300 - 1010 = 1290
        expected_qty = 2300 - 1010

        assert qty == expected_qty, f"库存不一致: 预期{expected_qty}，实际{qty}"


# ═══════════════════════════════════════════════════════════════
# 3. 税务申报测试
# ═══════════════════════════════════════════════════════════════
class TestTaxReporting:
    """季度税务申报测试"""

    def test_q1_vat_report(self, client):
        """Q1增值税报表"""
        resp = client.get("/api/tax-report", params={"year": 2026, "quarter": 1},
                         headers=HEADERS)
        assert resp.status_code == 200, f"Q1增值税报表失败: {resp.text}"
        data = resp.json()
        # 验证报表结构
        assert "output_tax_l1" in data, "Q1增值税报表缺少销项税数据"

    def test_q1_income_tax_report(self, client):
        """Q1企业所得税报表"""
        resp = client.get("/api/income-tax-report", params={"year": 2026, "quarter": 1},
                         headers=HEADERS)
        assert resp.status_code == 200, f"Q1所得税报表失败: {resp.text}"

    def test_q2_vat_report(self, client):
        """Q2增值税报表"""
        resp = client.get("/api/tax-report", params={"year": 2026, "quarter": 2},
                         headers=HEADERS)
        assert resp.status_code == 200, f"Q2增值税报表失败: {resp.text}"
        data = resp.json()
        # 验证报表结构
        assert "output_tax_l1" in data, "Q2增值税报表缺少销项税数据"

    def test_q2_income_tax_report(self, client):
        """Q2企业所得税报表"""
        resp = client.get("/api/income-tax-report", params={"year": 2026, "quarter": 2},
                         headers=HEADERS)
        assert resp.status_code == 200, f"Q2所得税报表失败: {resp.text}"


# ═══════════════════════════════════════════════════════════════
# 4. 边界条件测试
# ═══════════════════════════════════════════════════════════════
class TestBoundaryConditions:
    """边界条件测试"""

    def test_negative_quantity_sale(self, client, created_data):
        """测试负数量销售（发票驱动：quantity=-5 应被 schema 拒绝）"""
        pid = created_data["product_track_id"]
        
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-OUT-NEG-{UNIQUE}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "-100.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-06-30", "sale_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": -5, "unit_price": "20.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        # 负数量销售应该被拒绝（schema 校验 quantity > 0）
        assert resp.status_code in (400, 422), f"负数量销售应被拒绝，实际状态码: {resp.status_code}"

    def test_large_quantity_sale(self, client, created_data):
        """测试超大数量销售（超出库存，发票驱动）"""
        pid = created_data["product_track_id"]
        
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"INV-OUT-BIG-{UNIQUE}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "1999980.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
            "issue_date": "2026-06-30", "sale_order_action": "auto_create",
            "items": [
                {"product_id": pid, "quantity": 99999, "unit_price": "20.00", "tax_rate": "0"}
            ],
        }, headers=HEADERS)
        # 超大数量销售应该被拒绝（库存不足）
        assert resp.status_code in (400, 422), f"超大数量销售应被拒绝，实际状态码: {resp.status_code}"


# ═══════════════════════════════════════════════════════════════
# 5. 并发测试
# ═══════════════════════════════════════════════════════════════
class TestConcurrency:
    """并发操作测试"""

    def test_concurrent_sales(self, client, created_data):
        """测试并发销售（模拟多用户同时操作，发票驱动）"""
        pid = created_data["product_track_id"]

        # 库存由本用例兜底补足，不依赖前面月份的剩余量；补货失败直接红（G-28：不做运行期跳过）
        qty = get_stock(client, pid)
        if qty < 10:
            resp = client.post("/api/invoices/quick", json={
                "invoice_no": f"INV-IN-CONC-TOPUP-{UNIQUE}",
                "direction": "in", "invoice_type": "ordinary",
                "amount_with_tax": "200.00", "tax_rate": "0", "tax_amount": "0.00",
                "counterparty_name": "模拟供应商", "seller_name": "模拟供应商", "buyer_name": "本公司",
                "issue_date": "2026-06-30", "purchase_order_action": "auto_create",
                "items": [
                    {"product_id": pid, "quantity": 20, "unit_price": "10.00", "tax_rate": "0"}
                ],
            }, headers=HEADERS)
            assert resp.status_code in (200, 201), f"并发测试补货失败: {resp.text}"
            qty = get_stock(client, pid)
        else:
            assert qty >= 10, f"库存已足够：{qty}"
        assert qty >= 10, f"补货后库存仍不足 10：{qty}"

        # 尝试同时销售5个（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0）
        # 不含税合计 = 2*20 = 40
        results = []
        for i in range(5):
            resp = client.post("/api/invoices/quick", json={
                "invoice_no": f"INV-OUT-CONC-{UNIQUE}-{i}",
                "direction": "out", "invoice_type": "ordinary",
                "amount_with_tax": "40.00", "tax_rate": "0", "tax_amount": "0.00",
                "counterparty_name": "模拟客户", "seller_name": "本公司", "buyer_name": "模拟客户",
                "issue_date": "2026-06-30", "sale_order_action": "auto_create",
                "items": [
                    {"product_id": pid, "quantity": 2, "unit_price": "20.00", "tax_rate": "0"}
                ],
            }, headers=HEADERS)
            results.append(resp.status_code)
        
        # 至少应该有一些成功
        success_count = sum(1 for code in results if code in (200, 201))
        assert success_count > 0, f"并发销售全部失败: {results}"


# ═══════════════════════════════════════════════════════════════
# 6. 系统健康检查
# ═══════════════════════════════════════════════════════════════
class TestSystemHealth:
    """系统健康检查"""

    def test_health_check(self, client):
        """健康检查接口"""
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_enums_load(self, client):
        """枚举加载"""
        resp = client.get("/api/enums")
        assert resp.status_code == 200
        data = resp.json()
        assert "values" in data
        assert "labels" in data

    def test_accounts_list(self, client):
        """账本列表"""
        resp = client.get("/api/accounts")
        assert resp.status_code == 200
        accounts = resp.json()
        assert len(accounts) >= 1

"""
巧游电子 Q2 季度报税数据录入（通过 HTTP API）
"""
import requests, json

BASE = "http://127.0.0.1:8000"
H = {"X-Account-ID": "1", "X-Operator": "ai", "Content-Type": "application/json"}

def api(method, path, data=None):
    url = f"{BASE}{path}"
    try:
        if method == "GET":
            r = requests.get(url, headers=H, timeout=30)
        else:
            r = requests.request(method, url, headers=H, json=data, timeout=30)
        result = r.json() if r.text else {}
        if r.status_code >= 400:
            detail = result.get("detail", result.get("message", ""))
            if isinstance(detail, dict):
                detail = str(detail)[:200]
            print(f"  FAIL {method} {path}: {r.status_code} {detail}")
            return None
        print(f"  OK {method} {path}")
        return result
    except Exception as e:
        print(f"  ERR {method} {path}: {e}")
        return None

def items_from(resp):
    """extract items from paginated or flat response"""
    if isinstance(resp, list): return resp
    if isinstance(resp, dict): return resp.get("items", resp.get("data", []))
    return []

# ═══════ Phase 1: 查基础 ═══════
products_raw = api("GET", "/api/products")
prods = items_from(products_raw)
pids = {p["name"]: p["id"] for p in prods}
print(f"Products: {len(pids)} -> {list(pids.keys())}")

cust_raw = api("GET", "/api/customers")
custs = items_from(cust_raw)
cust_map = {c["name"]: c["id"] for c in custs}

bank_raw = api("GET", "/api/bank-accounts")
banks = items_from(bank_raw)
bank_id = banks[0]["id"] if banks else None

# ═══════ Phase 2: 4月 ═══════

# 4/4 固定资产
api("POST", "/api/fixed-assets", {
    "asset_code": "FA-001", "name": "联想Q7显示器",
    "original_value": 1665.67, "useful_life": 36,
    "start_date": "2026-04-04", "salvage_rate": 0.05,
    "depreciation_method": "年限平均法",
})
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 1665.67,
    "advance_date": "2026-04-04", "debit_account_code": "1601",
    "description": "购买联想Q7显示器",
})

# 4/21 销售专票
r1 = api("POST", "/api/invoices/quick", {
    "invoice_no": "26512000001644328636", "direction": "out", "invoice_type": "special",
    "amount_with_tax": 2400, "tax_rate": 0.01, "tax_amount": 23.76,
    "counterparty_name": "四川南山射钉紧固器材有限公司",
    "seller_name": "巧游电子科技", "buyer_name": "四川南山射钉紧固器材有限公司",
    "issue_date": "2026-04-21",
    "items": [{"product_id": pids["除湿机压缩机更换"], "quantity": 1, "unit_price": 2376.24, "tax_rate": 0.01}],
    "sale_order_action": "auto_create",
})
so6_id = r1.get("sale_order_id") if r1 else None

r2 = api("POST", "/api/invoices/quick", {
    "invoice_no": "26512000001644158521", "direction": "out", "invoice_type": "special",
    "amount_with_tax": 1800, "tax_rate": 0.01, "tax_amount": 17.82,
    "counterparty_name": "四川南山射钉紧固器材有限公司",
    "seller_name": "巧游电子科技", "buyer_name": "四川南山射钉紧固器材有限公司",
    "issue_date": "2026-04-21",
    "items": [{"product_id": pids["PLC工时费+欧姆龙模块"], "quantity": 1, "unit_price": 1782.18, "tax_rate": 0.01}],
    "sale_order_action": "auto_create",
})
so7_id = r2.get("sale_order_id") if r2 else None

# 4月房租水电
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 1300,
    "advance_date": "2026-04-30", "debit_account_code": "6601",
    "description": "4月房租",
})
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 120,
    "advance_date": "2026-04-30", "debit_account_code": "6601",
    "description": "4月水电",
})

# ═══════ Phase 3: 5月 ═══════
print(f"\nSO6={so6_id} SO7={so7_id}")

# Get sale order IDs from API
sales_raw = api("GET", "/api/sales")
sales = items_from(sales_raw)
print(f"Sales: {[(s['id'], s.get('order_no','?')) for s in sales]}")

# Map by date/amount to find correct SOs
so_map = {}
for s in sales:
    amt = float(s.get("total_price", 0))
    so_map[amt] = s["id"]
print(f"SO map: {so_map}")

# 5/20 收款
for amt in [1200, 2400, 1800]:
    soid = so_map.get(amt)
    if soid:
        api("POST", "/api/receipts", {
            "receipt_type": "sale", "related_entity_type": "sale_order",
            "related_entity_id": soid, "amount": amt,
            "receipt_date": "2026-05-20T10:00:00",
            "receipt_method": "company", "bank_account_id": bank_id,
        })

# 5月房租水电
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 1300,
    "advance_date": "2026-05-31", "debit_account_code": "6601",
    "description": "5月房租",
})
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 120,
    "advance_date": "2026-05-31", "debit_account_code": "6601",
    "description": "5月水电",
})

# ═══════ Phase 4: 6月 ═══════

# 6/17 纳税人类型切换
api("PUT", "/api/accounts/1", {"taxpayer_type": "general"})

# 6/17 陈洪亮垫付所得税
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 87.76,
    "advance_date": "2026-06-17", "debit_account_code": "222105",
    "description": "2025年度企业所得税",
})

# 6/17 联通销售
r_lt = api("POST", "/api/invoices/quick", {
    "invoice_no": "26512000001650000001", "direction": "out", "invoice_type": "special",
    "amount_with_tax": 21836, "tax_rate": 0.06, "tax_amount": 1236,
    "counterparty_name": "中国联通宜宾分公司",
    "seller_name": "巧游电子科技", "buyer_name": "中国联通宜宾分公司",
    "issue_date": "2026-06-17",
    "items": [{"product_id": pids["信息系统服务"], "quantity": 1, "unit_price": 20600, "tax_rate": 0.06}],
    "sale_order_action": "auto_create",
})
so_lt_id = r_lt.get("sale_order_id") if r_lt else None

# 6/21 收款联通
if so_lt_id:
    api("POST", "/api/receipts", {
        "receipt_type": "sale", "related_entity_type": "sale_order",
        "related_entity_id": so_lt_id, "amount": 21836,
        "receipt_date": "2026-06-21T10:00:00",
        "receipt_method": "company", "bank_account_id": bank_id,
    })

# 6/21 银行利息
api("POST", "/api/bank/entry", {
    "entry_type": "interest_income", "amount": 1.23,
    "transaction_date": "2026-06-21",
})

# 6/25 小米专票
api("POST", "/api/invoices/quick", {
    "invoice_no": "26117000000605776711", "direction": "in", "invoice_type": "special",
    "amount_with_tax": 132.19, "tax_rate": 0.06, "tax_amount": 7.48,
    "counterparty_name": "小米科技",
    "seller_name": "小米科技", "buyer_name": "巧游电子科技",
    "issue_date": "2026-06-25",
    "items": [{"product_id": pids["信息系统服务"], "quantity": 1, "unit_price": 124.71, "tax_rate": 0.06}],
    "purchase_order_action": "auto_create",
    "payment_method": "private_advance",
})

# 6/26 Q1所得税垫付
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 6.40,
    "advance_date": "2026-06-26", "debit_account_code": "222105",
    "description": "Q1所得税正税",
})
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 112.41,
    "advance_date": "2026-06-26", "debit_account_code": "1221",
    "description": "Q1所得税多缴挂账",
})
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 3.98,
    "advance_date": "2026-06-26", "debit_account_code": "6711",
    "description": "Q1所得税滞纳金",
})

# 6/30 房租水电
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 1300,
    "advance_date": "2026-06-30", "debit_account_code": "6601",
    "description": "6月房租",
})
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 120,
    "advance_date": "2026-06-30", "debit_account_code": "6601",
    "description": "6月水电",
})

# 白条成本
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 5387,
    "advance_date": "2026-06-17", "debit_account_code": "6601",
    "description": "联通项目硬件成本（白条）",
})
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 1500,
    "advance_date": "2026-06-17", "debit_account_code": "6601",
    "description": "联通项目安装费（白条）",
})
api("POST", "/api/personal-advances", {
    "advancer_name": "陈洪亮", "amount": 3500,
    "advance_date": "2026-06-17", "debit_account_code": "6602",
    "description": "联通项目销售佣金（白条）",
})

print("\n=== All Q2 business data recorded via API ===")

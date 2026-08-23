"""检查 BS 完整字段和平衡状态"""
import requests

HEADERS = {"X-Operator": "user", "X-Account-ID": "2"}
BASE = "http://localhost:8000/api"

# BS 完整数据
r = requests.get(f"{BASE}/financial-reports/balance-sheet?account_id=2&date=2026-06-30", headers=HEADERS)
bs = r.json()

print("=== BS 关键字段 ===")
summary = bs.get("summary", {})
print(f"总资产:        {summary.get('total_assets')}")
print(f"总负债:        {summary.get('total_liabilities')}")
print(f"总权益:        {summary.get('total_equity')}")
print(f"retained_earnings: {summary.get('retained_earnings')}")
print(f"vat_payable_l1:   {summary.get('vat_payable_l1')}")

print("\n=== balance_sheet 完整字段（非0项）===")
bs_data = bs.get("balance_sheet", {})
for key, val in bs_data.items():
    if isinstance(val, dict):
        v = val.get("value")
        if v and float(v) != 0:
            print(f"  {key}: {v}")
    elif isinstance(val, (int, float, str)):
        try:
            if float(val) != 0:
                print(f"  {key}: {val}")
        except:
            pass

# 检查 IS
print("\n=== 2026-Q2 利润表 ===")
r = requests.get(f"{BASE}/financial-reports/income-statement?account_id=2&period_start=2026-04-01&period_end=2026-06-30", headers=HEADERS)
is_data = r.json()
summary = is_data.get("summary", {})
print(f"营业收入:    {summary.get('revenue')}")
print(f"营业成本:    {summary.get('cogs')}")
print(f"管理费用:    {summary.get('management_expense')}")
print(f"财务费用:    {summary.get('financial_expense')}")
print(f"税金及附加:  {summary.get('surcharges')}")
print(f"营业利润:    {summary.get('operating_profit')}")
print(f"利润总额:    {summary.get('total_profit')}")
print(f"净利润:      {summary.get('net_profit')}")

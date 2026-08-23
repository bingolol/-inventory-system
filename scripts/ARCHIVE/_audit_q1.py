"""Q1 查漏补缺审计：列出所有已录入业务并汇总关键数字"""
import requests, json
from collections import defaultdict

HEADERS = {"X-Operator": "user", "X-Account-ID": "2", "Content-Type": "application/json"}
BASE = "http://localhost:8000/api"

print("=" * 70)
print("Q1 查漏补缺审计  account_id=2  period=2026-01-01 ~ 2026-03-31")
print("=" * 70)

# 1. 列出所有发票
print("\n【1】发票列表")
r = requests.get(f"{BASE}/invoices?account_id=2&limit=100", headers=HEADERS)
data = r.json()
items = data.get("items", data) if isinstance(data, dict) else data
inv_total = {"out_amount": 0, "out_tax": 0, "in_amount": 0, "in_tax": 0}
for inv in items:
    if not isinstance(inv, dict):
        continue
    direction = inv.get("direction")
    issue = inv.get("issue_date", "")
    if issue and issue >= "2026-01-01" and issue <= "2026-03-31":
        amt = float(inv.get("amount_without_tax", 0) or 0)
        tax = float(inv.get("tax_amount", 0) or 0)
        flag = "[销]" if direction == "out" else "[进]"
        print(f"  {flag} {issue[:10]} | {inv.get('invoice_no','')} | 价税{inv.get('amount_with_tax')} | 税{tax} | {inv.get('counterparty_name','')}")
        if direction == "out":
            inv_total["out_amount"] += amt
            inv_total["out_tax"] += tax
        else:
            inv_total["in_amount"] += amt
            inv_total["in_tax"] += tax
print(f"  合计: 销项销售额 {inv_total['out_amount']:.2f}, 销项税 {inv_total['out_tax']:.2f}")
print(f"        进项销售额 {inv_total['in_amount']:.2f}, 进项税 {inv_total['in_tax']:.2f}")

# 2. 列出收款
print("\n【2】收款列表")
try:
    r = requests.get(f"{BASE}/receipts?account_id=2&limit=100", headers=HEADERS)
    recs = r.json()
    if isinstance(recs, dict):
        recs = recs.get("items", [])
    rec_total = 0
    for rec in recs:
        if not isinstance(rec, dict):
            continue
        rd = str(rec.get("receipt_date", ""))[:10]
        if rd >= "2026-01-01" and rd <= "2026-03-31":
            amt = float(rec.get("amount", 0) or 0)
            rec_total += amt
            print(f"  {rd} | 金额 {amt} |
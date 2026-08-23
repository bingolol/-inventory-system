"""Q1 账务查漏补缺审计脚本"""
import requests, json
from datetime import datetime
from collections import defaultdict

HEADERS = {"X-Operator": "user", "X-Account-ID": "2", "Content-Type": "application/json"}
BASE = "http://localhost:8000/api"

print("=" * 70)
print("Q1（2026-01-01 ~ 2026-03-31）账务查漏补缺审计")
print("=" * 70)

# 1. 销售发票（销项）
print("\n【1】销项发票 (direction=out)")
r = requests.get(f"{BASE}/invoices?account_id=2&direction=out&limit=100", headers=HEADERS)
data = r.json()
items = data.get("items") or data.get("data", {}).get("items", [])
total_inv = Decimal
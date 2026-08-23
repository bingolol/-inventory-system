"""直接查 BS 数据"""
import requests

HEADERS = {"X-Operator": "user", "X-Account-ID": "2"}
BASE = "http://localhost:8000/api"

# BS
r = requests.get(f"{BASE}/financial-reports/balance-sheet?account_id=2&date=2026-06-30&reconcile=false", headers=HEADERS)
print(f"HTTP {r.status_code}")
data = r.json()

# 打印所有非空字段
print("\n=== BS 顶层字段 ===")
for k, v in data.items():
    if k in ("balance_sheet", "trace", "reconcile"):
        continue
    print(f"  {k}: {v}")

print("\n=== balance_sheet 字段（非0项）===")
bs = data.get("balance_sheet", {})
for k, v in bs.items():
    if isinstance(v, dict):
        val = v.get("value")
        if val is not None:
            try:
                if float(val) != 0:
                    print(f"  {k}: {val}")
            except:
                pass
    elif isinstance(v, (int, float)):
        if v != 0:
            print(f"  {k}: {v}")

# 计算 A = L + E
ta = bs.get("total_assets", {}).get("value", 0) if isinstance(bs.get("total_assets"), dict) else bs.get("total_assets", 0)
tl = bs.get("total_liabilities", {}).get("value", 0) if isinstance(bs.get("total_liabilities"), dict) else bs.get("total_liabilities", 0)
te = bs.get("total_equity", {}).get("value", 0) if isinstance(bs.get("total_equity"), dict) else bs.get("total_equity", 0)
print(f"\n总资产={ta}, 总负债={tl}, 总权益={te}, 差额={float(ta)-float(tl)-float(te)}")

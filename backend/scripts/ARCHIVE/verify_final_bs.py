"""验证巧游电子 BS 和 IS 报表"""
import os
import sys
from datetime import datetime
from decimal import Decimal

BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

import database
from database import SessionLocal
from crud.finance.balance_sheet import generate_balance_sheet
from crud.finance.income_statement import generate_income_statement

db = SessionLocal()
try:
    account_id = 2

    print("=" * 60)
    print("资产负债表 (BS) - 2026-07-15")
    print("=" * 60)
    bs = generate_balance_sheet(db, account_id, date="2026-07-15")
    for k, v in bs.items():
        if isinstance(v, (int, float, Decimal)):
            print(f"  {k:30s}: {v}")
        elif isinstance(v, dict):
            print(f"  {k:30s}: (dict with {len(v)} keys)")
        elif isinstance(v, list):
            print(f"  {k:30s}: (list with {len(v)} items)")
        else:
            print(f"  {k:30s}: {v}")

    # 检查 BS 平衡
    total_assets = Decimal(str(bs.get("total_assets", 0)))
    total_liabilities = Decimal(str(bs.get("total_liabilities", 0)))
    total_equity = Decimal(str(bs.get("total_equity", 0)))
    diff = total_assets - total_liabilities - total_equity
    print(f"\n平衡检查: 资产({total_assets}) - 负债({total_liabilities}) - 权益({total_equity}) = {diff}")
    if abs(diff) < Decimal("0.01"):
        print("✓ BS 平衡")
    else:
        print(f"✗ BS 不平衡，差异: {diff}")

    print("\n" + "=" * 60)
    print("利润表 (IS) - 2026-01 ~ 2026-07-15")
    print("=" * 60)
    is_ = generate_income_statement(db, account_id, start_date="2026-01-01", end_date="2026-07-15")
    for k, v in is_.items():
        if isinstance(v, (int, float, Decimal)):
            print(f"  {k:30s}: {v}")
        elif isinstance(v, dict):
            print(f"  {k:30s}: (dict with {len(v)} keys)")
        elif isinstance(v, list):
            print(f"  {k:30s}: (list with {len(v)} items)")
        else:
            print(f"  {k:30s}: {v}")

finally:
    db.close()

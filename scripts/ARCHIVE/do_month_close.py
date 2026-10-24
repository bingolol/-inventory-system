"""6 月月结（force=True 强制重跑）"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal, _request_write_perm
from commands.base import dispatch
from commands.month_end import MonthEndClose

db = SessionLocal()
_request_write_perm.set(True)

try:
    print("=== 6 月月结 (force=True) ===")
    result = dispatch(MonthEndClose(
        account_id=2, operator="陈洪亮",
        period="2026-06", force=True,
    ), db)
    db.commit()
    print(f"月结成功")
    if hasattr(result, 'summary'):
        print(f"  summary: {result.summary}")
    if hasattr(result, 'data'):
        print(f"  data: {result.data}")
    if hasattr(result, 'entity_id'):
        print(f"  entity_id: {result.entity_id}")
finally:
    db.close()

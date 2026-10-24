"""重做 6 月月结（force=True）+ 生成 BS/IS 报表"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal, _request_write_perm
from uow import unit_of_work
from commands.base import dispatch
from commands.month_end import MonthEndClose

db = SessionLocal()
try:
    _request_write_perm.set(True)
    print("写权限已开启")

    print("\n=== 重做 2026-06 月结 (force=True) ===")
    with unit_of_work(db):
        result = dispatch(MonthEndClose(
            account_id=2,
            operator="admin",
            period="2026-06",
            force=True,
        ), db)
    print(f"  结果: {result}")

finally:
    db.close()

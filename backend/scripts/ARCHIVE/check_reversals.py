"""检查 6 月月结凭证的冲红状态 + PeriodClose 表"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
from models_finance import AccountMove
from operation_result import EntityType

db = SessionLocal()
try:
    # 检查 id=66, 67, 69 是否有冲红凭证
    for mid in [66, 67, 69]:
        m = db.query(AccountMove).filter(AccountMove.id == mid).first()
        if m:
            # 查找指向它的冲红凭证
            rev = db.query(AccountMove).filter(
                AccountMove.reversed_entry_id == mid,
                AccountMove.is_reversal == True,
            ).first()
            print(f"Move id={mid}: type={m.move_type}, is_reversal={m.is_reversal}, "
                  f"reversed_entry_id={m.reversed_entry_id}, "
                  f"冲红凭证={'Move id='+str(rev.id) if rev else '无'}")

    # 查找所有 period_close 类型的凭证
    print("\n=== 所有 period_close 凭证 ===")
    moves = db.query(AccountMove).filter(
        AccountMove.move_type == EntityType.PERIOD_CLOSE,
    ).order_by(AccountMove.id).all()
    for m in moves:
        rev = db.query(AccountMove).filter(
            AccountMove.reversed_entry_id == m.id,
            AccountMove.is_reversal == True,
        ).first()
        print(f"  id={m.id}, date={m.date_l1}, is_reversal={m.is_reversal}, "
              f"source_id={m.source_id}, 冲红={'id='+str(rev.id) if rev else '无'}")

    # 查找 period_close 相关的表
    print("\n=== 查找 PeriodClose 表 ===")
    from sqlalchemy import inspect
    from database import get_engine
    insp = inspect(get_engine())
    tables = [t for t in insp.get_table_names() if 'period' in t.lower() or 'close' in t.lower() or 'month' in t.lower()]
    print(f"  相关表: {tables}")

    # 查看 month_end_close 相关模型
    print("\n=== 查看 MonthEndClose 模型 ===")
    try:
        from models_finance import MonthEndClose
        closes = db.query(MonthEndClose).all()
        for c in closes:
            print(f"  {c.__dict__}")
    except ImportError:
        print("  MonthEndClose 不存在")

    # 搜索所有 models 模块中的 close 相关类
    print("\n=== 搜索 close 相关模型 ===")
    import models_finance
    for name in dir(models_finance):
        if 'close' in name.lower() or 'period' in name.lower():
            print(f"  {name}")

finally:
    db.close()

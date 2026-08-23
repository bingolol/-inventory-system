"""查 move_id=80 的创建时间和上下文"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
from models_finance import AccountMove

db = SessionLocal()
try:
    for mid in [80, 88, 94, 95, 99, 100, 101]:
        m = db.query(AccountMove).filter(AccountMove.id == mid).first()
        if m:
            print(f"move id={m.id}, name={m.name}, date={m.date_l1}, "
                  f"source={m.source_model}/{m.source_id}, is_reversal={m.is_reversal}, "
                  f"created_at={m.created_at}")
finally:
    db.close()

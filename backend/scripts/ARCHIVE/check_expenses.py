"""查询 6-17 所有费用"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
import models
from datetime import datetime

db = SessionLocal()
try:
    expenses = db.query(models.Expense).filter(
        models.Expense.account_id == 2,
        models.Expense.expense_date_l1 >= datetime(2026, 6, 17),
        models.Expense.expense_date_l1 < datetime(2026, 6, 18),
    ).all()
    print(f"6-17 费用（共 {len(expenses)} 条）:")
    for e in expenses:
        print(f"  id={e.id}, category={e.category}, functional={e.functional_category}, "
              f"amount={e.amount_l1}, payment={e.payment_method}")
        print(f"    desc={e.description[:60]}")
finally:
    db.close()

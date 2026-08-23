"""验证账本2 BS是否平衡"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from database import SessionLocal
from rules.runtime_checks import check_accounting_equation, check_global_balance
from models_finance import Ledger
from models import Account
from datetime import date, datetime
from utils import end_of_day
from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from reports.definitions.balance_sheet import BALANCE_SHEET

db = SessionLocal()
acct = db.query(Account).filter(Account.id == 2).first()
ledger = db.query(Ledger).filter(Ledger.code == acct.code).first()

v1 = check_global_balance(db, {"ledger_id": ledger.id})
v2 = check_accounting_equation(db, {"ledger_id": ledger.id, "report_date": date.today()})

print(f"check_global_balance: {len(v1)} violations")
for v in v1:
    print(f"  {v.message}")

print(f"check_accounting_equation: {len(v2)} violations")
for v in v2:
    print(f"  {v.message}")
    if v.detail:
        print(f"    assets={v.detail.get('assets')}")
        print(f"    liabilities={v.detail.get('liabilities')}")
        print(f"    equity={v.detail.get('equity')}")
        print(f"    profit={v.detail.get('profit')}")
        print(f"    diff={v.detail.get('diff')}")

# DSL BS
sn = LedgerSnapshot(db, 2, bs_cutoff=end_of_day(datetime.now()))
engine = ReportEngine()
result = engine.execute(BALANCE_SHEET, sn, trace=False)
vals = {}
for k, v in result.items():
    vals[k] = v if isinstance(v, (int, float)) else v.get("value", 0) if isinstance(v, dict) else 0

a = vals["total_assets"]
l_ = vals["total_liabilities"]
e = vals["total_equity"]
diff = a - l_ - e

print(f"\nDSL BS (ReportEngine):")
print(f"  assets={a}  liabilities={l_}  equity={e}")
print(f"  diff={diff}  balanced={abs(diff) <= 0.01}")
print(f"  inventory={vals.get('inventory')}")

db.close()

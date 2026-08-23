"""BS 对账诊断"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import SessionLocal
from datetime import datetime
from utils import end_of_day
from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.reconcile import ReportReconciliation

db = SessionLocal()
aid = 2
now = datetime.now()

sn = LedgerSnapshot(db, aid, bs_cutoff=end_of_day(now))
engine = ReportEngine()
result = engine.execute(BALANCE_SHEET, sn, trace=False)

def flat(r):
    out = {}
    for k, v in r.items():
        out[k] = v if isinstance(v, (int, float)) else v.get('value', 0) if isinstance(v, dict) else 0.0
    return out

vals = flat(result)
print('=== DSL BS (ReportEngine) ===')
for k in ['total_assets','total_liabilities','total_equity','period_profit',
          'current_year_profit','retained_earnings','inventory','other_receivable',
          'monetary_funds','accounts_receivable','prepayments','paid_in_capital',
          'prepaid_tax','deferred_assets','total_current_assets']:
    print(f'  {k} = {vals.get(k, 0)}')
diff = vals.get('total_assets',0) - vals.get('total_liabilities',0) - vals.get('total_equity',0)
print(f'  diff = {diff}')
print(f'  balanced = {abs(diff) <= 0.01}')

print('\n=== 独立 SQL 对账 (reconcile) ===')
recon = ReportReconciliation(db, sn, 'balance_sheet')
recon_result = recon.reconcile(BALANCE_SHEET, {k: v for k,v in vals.items()}, source_mode='invoice')
print(f'对账: {recon_result.total_count}字段, 验证{recon_result.verified_count}, 匹配{recon_result.matched_count}, 不匹配{recon_result.mismatched_count}')
for f in recon_result.mismatches():
    print(f'  MISMATCH [{f.key}] {f.label}: engine={f.engine_value} sql={f.sql_value} diff={f.diff}')

db.close()

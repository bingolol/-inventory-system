"""打印账本2 BS"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from database import SessionLocal
from datetime import datetime
from utils import end_of_day
from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from reports.definitions.balance_sheet import BALANCE_SHEET

db = SessionLocal()
sn = LedgerSnapshot(db, 2, bs_cutoff=end_of_day(datetime.now()))
engine = ReportEngine()
r = engine.execute(BALANCE_SHEET, sn, trace=False)

def v(k):
    return float(r[k])

print("资产负债表")
print(f"截止: {datetime.now().strftime('%Y-%m-%d')}")
print()
print("资 产")
print(f"  货币资金         {v('monetary_funds'):>12,.2f}")
print(f"  应收账款         {v('accounts_receivable'):>12,.2f}")
print(f"  预付账款         {v('prepayments'):>12,.2f}")
print(f"  存货             {v('inventory'):>12,.2f}")
print(f"  其他应收款       {v('other_receivable'):>12,.2f}")
print(f"  流动资产合计     {v('total_current_assets'):>12,.2f}")
print(f"  固定资产原值     {v('fixed_assets_original'):>12,.2f}")
print(f"  减：累计折旧     {v('accumulated_depreciation'):>12,.2f}")
print(f"  固定资产净值     {v('fixed_assets_net'):>12,.2f}")
print(f"  非流动资产合计   {v('total_non_current_assets'):>12,.2f}")
print(f"  资产总计         {v('total_assets'):>12,.2f}")
print()
print("负债和所有者权益")
print(f"  应付账款         {v('accounts_payable'):>12,.2f}")
print(f"  其他应付款       {v('other_payable'):>12,.2f}")
print(f"  应交税费         {v('tax_payable'):>12,.2f}")
print(f"  流动负债合计     {v('total_current_liabilities'):>12,.2f}")
print(f"  非流动负债合计   {v('total_non_current_liabilities'):>12,.2f}")
print(f"  负债合计         {v('total_liabilities'):>12,.2f}")
print(f"  实收资本         {v('paid_in_capital'):>12,.2f}")
print(f"  留存收益         {v('retained_earnings'):>12,.2f}")
print(f"  当期净利润       {v('period_profit'):>12,.2f}")
print(f"  所有者权益合计   {v('total_equity'):>12,.2f}")
print(f"  负债和权益总计   {v('total_liabilities_and_equity'):>12,.2f}")
print()
diff = v("total_assets") - v("total_liabilities") - v("total_equity")
print(f"差额: {diff:.2f}  {'平衡' if abs(diff) < 0.01 else '不平衡'}")

db.close()

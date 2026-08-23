"""诊断账本2不平衡的原因"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy import func, case

from database import SessionLocal
from models import Account, BankAccount, BankTransaction, CashFlowTransaction
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from utils import _d, Q2
from enums import OrderStatus, PaymentStatus
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.opening_balances import get_latest_opening_balance
from crud.finance.balance_sheet import generate_balance_sheet

db = SessionLocal()

def hr(title):
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")

# 1. 列出所有账本
hr("所有账本")
accounts = db.query(Account).all()
for a in accounts:
    print(f"  ID={a.id}  name={a.name}  code={a.code}  taxpayer_type={a.taxpayer_type_l3}")

# 2. 找出账本2
acct_2 = db.query(Account).filter(Account.id == 2).first()
if not acct_2:
    print("\n账本2不存在！")
    db.close()
    sys.exit(1)

print(f"\n账本2: {acct_2.name}, code={acct_2.code}, type={acct_2.taxpayer_type_l3}")

# 3. 找到对应 Ledger
ledger_2 = db.query(Ledger).filter(Ledger.code == acct_2.code).first()
if not ledger_2:
    print(f"账本2 (code={acct_2.code}) 无对应 Ledger!")
    db.close()
    sys.exit(1)

hr("Ledger 信息")
print(f"  Ledger.id={ledger_2.id}  name={ledger_2.name}  code={ledger_2.code}")

# 4. 查所有科目
hr("科目表")
las = db.query(LedgerAccount).filter(LedgerAccount.ledger_id == ledger_2.id).order_by(LedgerAccount.code).all()
for la in las:
    print(f"  {la.code} {la.name}  type={la.account_type}")

# 5. 查期初余额
hr("期初余额")
ob = get_latest_opening_balance(db, 2, datetime.now().strftime("%Y-%m-%d"))
if ob:
    for col in ['cash_balance_l1', 'bank_balance_l1', 'accounts_receivable_l1',
                'inventory_value_l1', 'fixed_assets_original_l1',
                'accumulated_depreciation_l1', 'intangible_assets_original_l1',
                'accumulated_amortization_l1', 'accounts_payable_l1',
                'tax_payable_l1', 'long_term_borrowings_l1', 'paid_in_capital_l1',
                'retained_earnings_l1', 'date_l1']:
        print(f"  {col}: {getattr(ob, col, 'N/A')}")
    # 快速算一下期初平衡
    asset_side = _d(ob.cash_balance_l1) + _d(ob.bank_balance_l1) + _d(ob.accounts_receivable_l1) + _d(ob.inventory_value_l1) + _d(ob.fixed_assets_original_l1) - _d(ob.accumulated_depreciation_l1) + _d(ob.intangible_assets_original_l1) - _d(ob.accumulated_amortization_l1)
    liability_equity = _d(ob.accounts_payable_l1) + _d(ob.tax_payable_l1) + _d(ob.long_term_borrowings_l1) + _d(ob.paid_in_capital_l1) + _d(ob.retained_earnings_l1)
    print(f"  期初资产: {asset_side}, 期初负债+权益: {liability_equity}, 差: {asset_side - liability_equity}")
else:
    print("  无期初余额")

# 6. 查所有凭证（含分录）
hr("所有凭证")
moves = db.query(AccountMove).filter(
    AccountMove.ledger_id == ledger_2.id,
).order_by(AccountMove.date_l1).all()

for m in moves:
    lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all()
    debit_sum = sum((l.debit_l2 or Decimal("0")) for l in lines)
    credit_sum = sum((l.credit_l2 or Decimal("0")) for l in lines)
    balanced = abs(debit_sum - credit_sum) <= Q2
    status = "OK" if balanced else "IMBALANCE!"
    print(f"  [{m.id}] {m.name} | date={m.date_l1} | state={m.state} | source={m.source_model}:{m.source_id} | dr={debit_sum} cr={credit_sum} | {status}")
    for l in lines:
        la = db.query(LedgerAccount).filter(LedgerAccount.id == l.ledger_account_id).first()
        code = la.code if la else "?"
        print(f"      {code} {la.name if la else '?'}: dr={l.debit_l2} cr={l.credit_l2}")

# 7. 全局借贷平衡
hr("全局借贷平衡 (posted only)")
total_debit = db.query(func.sum(AccountMoveLine.debit_l2)).join(AccountMove
    ).filter(AccountMove.ledger_id == ledger_2.id, AccountMove.state == "posted").scalar()
total_credit = db.query(func.sum(AccountMoveLine.credit_l2)).join(AccountMove
    ).filter(AccountMove.ledger_id == ledger_2.id, AccountMove.state == "posted").scalar()
td = _d(total_debit)
tc = _d(total_credit)
print(f"  Σdebit={td}  Σcredit={tc}  差={td - tc}")

# 8. 按科目汇总
hr("各科目余额 (posted only, 全期)")
from sqlalchemy import and_
la_balances = db.query(
    LedgerAccount.code, LedgerAccount.name, LedgerAccount.account_type,
    func.sum(AccountMoveLine.debit_l2).label("d"),
    func.sum(AccountMoveLine.credit_l2).label("c"),
).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id
).join(AccountMove, AccountMoveLine.move_id == AccountMove.id
).filter(
    LedgerAccount.ledger_id == ledger_2.id,
    AccountMove.state == "posted",
).group_by(LedgerAccount.code).order_by(LedgerAccount.code).all()

for code, name, atype, d, c in la_balances:
    d = _d(d)
    c = _d(c)
    if atype in ("asset", "asset_receivable", "asset_prepaid", "expense"):
        bal = d - c
    else:
        bal = c - d
    print(f"  {code:6s} {name:10s} type={atype:15s} dr={str(d):>10s} cr={str(c):>10s} bal={bal}")

# 9. 按科目类型分组（会计方程式）
hr("会计方程式 (posted only, 全期)")
from collections import defaultdict
type_sums = defaultdict(lambda: (Decimal("0"), Decimal("0")))
for code, name, atype, d, c in la_balances:
    type_sums[atype] = (type_sums[atype][0] + _d(d), type_sums[atype][1] + _d(c))

def net(typ, side):
    d, c = type_sums.get(typ, (Decimal("0"), Decimal("0")))
    return d - c if side == "debit" else c - d

assets = net("asset", "debit") + net("asset_receivable", "debit") + net("asset_prepaid", "debit") - net("asset_contra", "credit")
liabilities = net("liability", "credit") + net("liability_payable", "credit") + net("liability_advance", "credit")
equity = net("equity", "credit")
income = net("income", "credit")
expense = net("expense", "debit")
profit = income - expense
rhs = liabilities + equity + profit
diff = assets - rhs

print(f"  资产(A) = {assets}")
print(f"  负债(L) = {liabilities}")
print(f"  权益(E) = {equity}")
print(f"  收入 = {income}")
print(f"  费用 = {expense}")
print(f"  损益净额(P) = {profit}")
print(f"  L+E+P = {rhs}")
print(f"  A - (L+E+P) = {diff}")

# 10. 检查是否有 draft 或者异常状态
hr("draft 凭证")
draft_moves = db.query(AccountMove).filter(
    AccountMove.ledger_id == ledger_2.id,
    AccountMove.state != "posted"
).all()
for m in draft_moves:
    print(f"  [{m.id}] {m.name} state={m.state} date={m.date_l1}")

# 11. BS 报表
hr("资产负债表 (最新)")
from datetime import date
try:
    bs = generate_balance_sheet(db, 2, date.today().strftime("%Y-%m-%d"))
    print(f"  balanced={bs['balanced']}")
    print(f"  diff={bs['diff']}")
    print(f"  资产总计 = {bs['total_assets']}")
    print(f"  负债合计 = {bs['total_liabilities']}")
    print(f"  权益合计 = {bs['total_equity']}")
    print(f"  货币资金 = {bs['monetary_funds']}")
    print(f"  应收账款 = {bs['accounts_receivable']}")
    print(f"  预付账款 = {bs['prepayments']}")
    print(f"  存货 = {bs['inventory']}")
    print(f"  应付账款 = {bs['accounts_payable']}")
    print(f"  应交税费 = {bs['tax_payable']}")
    print(f"  实收资本 = {bs['paid_in_capital']}")
    print(f"  留存收益 = {bs['retained_earnings']}")
    print(f"  当期净利润 = {bs['period_profit']}")
    print(f"  周期收入 = {bs['period_revenue']}")
    print(f"  周期成本 = {bs['period_cogs']}")
    print(f"  周期费用 = {bs['period_expenses']}")
except Exception as e:
    print(f"  生成BS报错: {e}")
    import traceback
    traceback.print_exc()

# 12. 银行相关数据
hr("银行账户/流水")
banks = db.query(BankAccount).filter(BankAccount.account_id == 2).all()
for b in banks:
    print(f"  BankAccount.id={b.id} name={b.account_name} bank={b.bank_name} balance={b.balance_l4}")
    txns = db.query(BankTransaction).filter(BankTransaction.bank_account_id == b.id).all()
    for t in txns:
        print(f"    txn[{t.id}] type={t.transaction_type} amount={t.amount_l2} date={t.transaction_date_l1}")

# 13. 库存流水
hr("库存流水")
import models as m
moves = db.query(m.StockMove).filter(m.StockMove.account_id == 2).all()
for sm in moves:
    print(f"  [{sm.id}] product_id={sm.product_id} qty={sm.quantity_l1} unit_cost={sm.unit_cost_l2} total_cost={sm.total_cost_l2} date={sm.move_date_l1} source={sm.source_type}:{sm.source_id}")

db.close()

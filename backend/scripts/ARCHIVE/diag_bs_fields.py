"""诊断 BS 报表引擎字段值"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from finance_integration import get_or_create_ledger_id
from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from reports.definitions.balance_sheet import BALANCE_SHEET
from datetime import datetime
from utils import end_of_day

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)
    cutoff = end_of_day(datetime(2026, 6, 30))

    sn = LedgerSnapshot(db, 2, bs_cutoff=cutoff)
    engine = ReportEngine()
    result = engine.execute(BALANCE_SHEET, sn, trace=False, source_mode="invoice")
    fields = result

    print("=== BS 关键字段诊断 ===")
    print(f"\n【资产侧】")
    print(f"  ending_bank: {fields.get('ending_bank')}")
    print(f"  other_receivable: {fields.get('other_receivable')}")
    print(f"  inventory: {fields.get('inventory')}")
    print(f"  total_current_assets: {fields.get('total_current_assets')}")
    print(f"  fixed_assets_net: {fields.get('fixed_assets_net')}")
    print(f"  total_assets: {fields.get('total_assets')}")

    print(f"\n【负债侧】")
    print(f"  vat_payable_l1: {fields.get('vat_payable_l1')}")
    print(f"  surcharge_liability: {fields.get('surcharge_liability')}")
    print(f"  income_tax_liability: {fields.get('income_tax_liability')}")
    print(f"  other_payable: {fields.get('other_payable')}")
    print(f"  total_liabilities: {fields.get('total_liabilities')}")

    print(f"\n【权益侧】")
    print(f"  paid_in_capital: {fields.get('paid_in_capital')}")
    print(f"  current_year_profit (4103): {fields.get('current_year_profit')}")
    print(f"  retained_earnings_prev (4104): {fields.get('retained_earnings_prev')}")
    print(f"  _opening_retained: {fields.get('_opening_retained')}")
    print(f"  retained_earnings: {fields.get('retained_earnings')}")
    print(f"  period_profit: {fields.get('period_profit')}")
    print(f"  total_equity: {fields.get('total_equity')}")

    print(f"\n【平衡检查】")
    ta = fields.get('total_assets', Decimal("0")) or Decimal("0")
    tl = fields.get('total_liabilities', Decimal("0")) or Decimal("0")
    te = fields.get('total_equity', Decimal("0")) or Decimal("0")
    print(f"  资产: {ta}")
    print(f"  负债: {tl}")
    print(f"  权益: {te}")
    print(f"  负债+权益: {tl + te}")
    print(f"  差额: {ta - tl - te}")

    # 如果 period_profit != 0，查原因
    pp = fields.get('period_profit', Decimal("0")) or Decimal("0")
    if pp != 0:
        print(f"\n【period_profit 双重计算诊断】")
        print(f"  period_profit = {pp} (应为 0，月结后 P&L 应被 period_close 抵消)")
        # 查 P&L 各科目净值
        sn = LedgerSnapshot(db, ledger_id, cutoff)
        pnl_codes = ["6001", "6051", "6301", "6111", "6401", "6403",
                     "6601", "6602", "6603", "6801", "6701", "6711"]
        for code in pnl_codes:
            bal = sn.bal(code)  # d-c
            if bal != 0:
                print(f"  {code}: bal(d-c)={bal}, c-d={-bal}")

    # 如果 other_receivable == 0，查 1221 实际余额
    or_val = fields.get('other_receivable', Decimal("0")) or Decimal("0")
    if or_val == 0:
        print(f"\n【other_receivable 丢失诊断】")
        sn = LedgerSnapshot(db, ledger_id, cutoff)
        bal_1221 = sn.bal("1221")
        print(f"  1221 直接余额: {bal_1221}")
        # 查 1221 的所有凭证行
        from models_finance import LedgerAccount, AccountMoveLine, AccountMove
        acct = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id,
            LedgerAccount.code == "1221",
        ).first()
        if acct:
            lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
                AccountMoveLine.ledger_account_id == acct.id,
                AccountMove.date_l1 <= cutoff,
            ).all()
            print(f"  1221 凭证行数: {len(lines)}")
            for l in lines:
                m = l.move
                print(f"    move_id={m.id}, name={m.name}, date={m.date_l1}, "
                      f"借={l.debit_l2}, 贷={l.credit_l2}, is_reversal={m.is_reversal}")

finally:
    db.close()

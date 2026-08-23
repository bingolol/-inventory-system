"""查 BS 不平衡原因 - 月结后差额 -1243.48"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from finance_integration import get_or_create_ledger_id
from datetime import date

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)
    cutoff = date(2026, 6, 30)

    # 完整查所有科目余额
    print("=== 所有非零科目余额（截止 2026-06-30）===")
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()

    total_debit = Decimal("0")
    total_credit = Decimal("0")
    assets = Decimal("0")
    liabilities = Decimal("0")
    equity = Decimal("0")
    pnl = Decimal("0")

    for a in accts:
        lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            AccountMoveLine.ledger_account_id == a.id,
            AccountMove.date_l1 <= cutoff,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        bal = debit - credit
        if bal != 0:
            print(f"  {a.code} {a.name}: 借={debit} 贷={credit} 余额={bal}")
            total_debit += debit
            total_credit += credit
            if a.code.startswith("1"):
                assets += bal
            elif a.code.startswith("2"):
                if bal < 0:
                    liabilities += -bal
            elif a.code.startswith("4"):
                equity += -bal
            elif a.code.startswith("5") or a.code.startswith("6"):
                # 损益类：贷方余额（收入）为正，借方余额（费用）为负
                pnl += -bal  # 收入增加权益，费用减少权益

    print(f"\n借方累计: {total_debit}")
    print(f"贷方累计: {total_credit}")
    print(f"借贷差额: {total_debit - total_credit}")
    print(f"\n资产合计: {assets}")
    print(f"负债合计: {liabilities}")
    print(f"权益合计: {equity}")
    print(f"损益类余额(未结转): {pnl}")
    print(f"负债+权益+损益: {liabilities + equity + pnl}")
    print(f"资产 - (负债+权益+损益): {assets - liabilities - equity - pnl}")
    print(f"资产 - (负债+权益): {assets - liabilities - equity}")

finally:
    db.close()

"""查所有应交税费科目余额 - 应该清零转到 2241 陈洪亮垫付"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import LedgerAccount, AccountMoveLine
from finance_integration import get_or_create_ledger_id

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)

    print("=== 所有 2221xx 应交税费科目余额 ===")
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code.like("2221%"),
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()

    total_liability = Decimal("0")
    for a in accts:
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == a.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        balance = debit - credit  # 正=借方余额(留抵), 负=贷方余额(欠税)
        if balance != 0:
            print(f"  {a.code} {a.name}: 借={debit} 贷={credit} 余额={balance} "
                  f"({'欠税' if balance < 0 else '留抵/多缴'})")
            if balance < 0:
                total_liability += -balance

    print(f"\n欠税合计(应转 2241): {total_liability}")

    # 2241 其他应付款当前余额
    print("\n=== 2241 其他应付款当前余额 ===")
    acct_2241 = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == "2241",
    ).first()
    if acct_2241:
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == acct_2241.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        print(f"  2241 {acct_2241.name}: 借={debit} 贷={credit} 余额={debit-credit} "
              f"(贷方余额=欠陈洪亮)")

finally:
    db.close()

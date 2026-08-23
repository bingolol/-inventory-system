"""查 222110 城建税科目所有凭证明细，找 1.45 元差额来源"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from finance_integration import get_or_create_ledger_id

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)
    acct = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == "222110",
    ).first()

    print(f"=== 222110 {acct.name} 所有凭证明细 ===")
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.ledger_account_id == acct.id,
    ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).order_by(AccountMove.id).all()

    total_debit = Decimal("0")
    total_credit = Decimal("0")
    for l in lines:
        m = l.move
        delta = (l.debit_l2 or Decimal("0")) - (l.credit_l2 or Decimal("0"))
        total_debit += (l.debit_l2 or Decimal("0"))
        total_credit += (l.credit_l2 or Decimal("0"))
        print(f"  move_id={m.id}, name={m.name}, date={m.date_l1}, "
              f"source={m.source_model}/{m.source_id}, is_reversal={m.is_reversal}, "
              f"借={l.debit_l2}, 贷={l.credit_l2}, 变动={delta}")

    print(f"\n借方累计: {total_debit}")
    print(f"贷方累计: {total_credit}")
    print(f"余额: {total_debit - total_credit}")

finally:
    db.close()

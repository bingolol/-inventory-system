"""查银行账户余额与实际差异 - 35236 vs 35015.04 = 220.96"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from models import BankAccount
from finance_integration import get_or_create_ledger_id
from datetime import date

db = SessionLocal()
try:
    # 1. 查银行账户
    print("=== 银行账户表 ===")
    banks = db.query(BankAccount).filter(BankAccount.account_id == 2).all()
    for b in banks:
        print(f"  id={b.id}, bank_name={b.bank_name}, account_no={b.account_number}, balance_l4={b.balance_l4}")

    # 2. 查 1002 银行存款科目余额
    print("\n=== 1002 银行存款科目 ===")
    ledger_id = get_or_create_ledger_id(db, 2)
    acct = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == "1002",
    ).first()
    if acct:
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == acct.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        print(f"  借方累计: {debit}")
        print(f"  贷方累计: {credit}")
        print(f"  余额(借-贷): {debit - credit}")

    # 3. 列出所有影响银行存款的交易（按时间）
    print("\n=== 所有影响 1002 银行存款的凭证（按时间）===")
    moves_with_bank = db.query(AccountMove).join(
        AccountMoveLine, AccountMoveLine.move_id == AccountMove.id
    ).filter(
        AccountMoveLine.ledger_account_id == acct.id,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.date_l1, AccountMove.id).distinct().all()

    bank_total = Decimal("0")
    for m in moves_with_bank:
        # 找出银行科目行
        bank_lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == m.id,
            AccountMoveLine.ledger_account_id == acct.id,
        ).all()
        bank_delta = sum((l.debit_l2 or Decimal("0")) - (l.credit_l2 or Decimal("0")) for l in bank_lines)
        bank_total += bank_delta
        print(f"  {m.date_l1} | {m.name} | source={m.source_model}/{m.source_id} | 银行变动={bank_delta} | 累计={bank_total}")

    print(f"\n银行存款总余额（按凭证累加）: {bank_total}")
    print(f"用户实际银行余额: 35015.04")
    print(f"差额: {bank_total - Decimal('35015.04')}")

    # 4. 查询银行账户表的字段
    print("\n=== BankAccount 字段 ===")
    print(f"  columns: {[c.name for c in BankAccount.__table__.columns]}")

finally:
    db.close()

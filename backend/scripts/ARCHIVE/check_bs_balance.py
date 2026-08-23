"""检查 BS 平衡 + 提取完整字段"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from finance_integration import get_or_create_ledger_id
from operation_result import EntityType
from decimal import Decimal

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)

    # 查询所有科目余额
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()

    print("=== 2026-06-30 科目余额 ===")
    total_debit = Decimal("0")
    total_credit = Decimal("0")
    for a in accts:
        if a.balance is not None and a.balance != 0:
            print(f"  {a.code} {a.name}: balance={a.balance} (debit={a.debit_balance}, credit={a.credit_balance})")
            if a.debit_balance:
                total_debit += a.debit_balance
            if a.credit_balance:
                total_credit += a.credit_balance

    print(f"\n借方合计: {total_debit}")
    print(f"贷方合计: {total_credit}")
    print(f"差额: {total_debit - total_credit}")

finally:
    db.close()

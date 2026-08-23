"""直接从总账计算 BS 平衡 + 查找差异来源"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from finance_integration import get_or_create_ledger_id

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)

    # 直接查所有叶子科目余额（截至 2026-06-30）
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()

    print("=== 2026-06-30 科目余额 ===")
    total_debit = Decimal("0")
    total_credit = Decimal("0")
    assets = Decimal("0")
    liabilities = Decimal("0")
    equity = Decimal("0")

    for a in accts:
        # 直接查询该科目的借贷累计
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == a.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        balance = debit - credit
        if balance != 0:
            code = a.code
            print(f"  {code} {a.name}: D={debit} C={credit} 余额={balance}")
            total_debit += debit
            total_credit += credit
            # 分类
            if code.startswith("1"):
                assets += balance
            elif code.startswith("2"):
                liabilities -= balance  # 负债贷方为正
            elif code.startswith("4"):
                equity -= balance  # 权益贷方为正

    print(f"\n借方累计: {total_debit}")
    print(f"贷方累计: {total_credit}")
    print(f"借贷差额: {total_debit - total_credit}")
    print(f"\n资产合计(1类): {assets}")
    print(f"负债合计(2类): {liabilities}")
    print(f"权益合计(4类): {equity}")
    print(f"负债+权益: {liabilities + equity}")
    print(f"资产 - (负债+权益): {assets - liabilities - equity}")
finally:
    db.close()

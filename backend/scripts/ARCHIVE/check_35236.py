"""查 35236 数字来源 - 可能是 BS 货币资金 = 1001 现金 + 1002 银行存款"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from finance_integration import get_or_create_ledger_id

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)

    # 查 1001 库存现金、1002 银行存款、1010 其他货币资金等所有 1 类科目开头为 10 的
    print("=== 所有 100x 类科目余额 ===")
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code.like("100%"),
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()

    total = Decimal("0")
    for a in accts:
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == a.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        balance = debit - credit
        if balance != 0:
            print(f"  {a.code} {a.name}: 借={debit} 贷={credit} 余额={balance}")
            total += balance

    print(f"\n100x 类合计: {total}")
    print(f"用户看到的 35236 - 35015.04 = {Decimal('35236') - Decimal('35015.04')}")
    print(f"100x 合计 - 35015.04 = {total - Decimal('35015.04')}")

    # 也查一下 1101 交易性金融资产等所有 1 开头的流动资产
    print("\n=== 所有 1 开头科目余额（前 20 个非零）===")
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code.like("1%"),
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()

    for a in accts[:30]:
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == a.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        balance = debit - credit
        if balance != 0:
            print(f"  {a.code} {a.name}: 余额={balance}")

finally:
    db.close()

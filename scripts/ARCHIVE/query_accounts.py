"""查询科目代码 + 现有客户/银行账户"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
import models
from models_finance import LedgerAccount, Ledger
from operation_result import EntityType

db = SessionLocal()
try:
    # 查询 ledger_id
    ledger = db.query(Ledger).filter(Ledger.code == "acc_858936").first()
    print(f"Ledger: id={ledger.id if ledger else 'N/A'}, code=acc_858936")

    # 查询费用类科目
    print("\n=== 费用类科目 (6601/6602/6401/6403) ===")
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code.like("64%") | LedgerAccount.code.like("66%"),
    ).order_by(LedgerAccount.code).all()
    for a in accts:
        print(f"  {a.code} {a.name} (leaf={a.is_leaf}, type={a.account_type})")

    # 查询 2241 其他应付款
    print("\n=== 22xx 负债类科目 ===")
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code.like("22%"),
    ).order_by(LedgerAccount.code).all()
    for a in accts:
        print(f"  {a.code} {a.name} (leaf={a.is_leaf})")

    # 查询客户
    print("\n=== 客户 ===")
    customers = db.query(models.Customer).filter(models.Customer.account_id == 2).all()
    for c in customers:
        print(f"  id={c.id}, name={c.name}")

    # 查询供应商
    print("\n=== 供应商 ===")
    suppliers = db.query(models.Supplier).filter(models.Supplier.account_id == 2).all()
    for s in suppliers:
        print(f"  id={s.id}, name={s.name}")

    # 查询银行账户
    print("\n=== 银行账户 ===")
    from models_bank import BankAccount
    banks = db.query(BankAccount).filter(BankAccount.account_id == 2).all()
    for b in banks:
        print(f"  id={b.id}, name={b.name}, balance={b.balance}")

    # 查询 6051 其他业务收入（利息收入可能用这个或 6603 财务费用）
    print("\n=== 60xx 收入类科目 ===")
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code.like("60%"),
    ).order_by(LedgerAccount.code).all()
    for a in accts:
        print(f"  {a.code} {a.name} (leaf={a.is_leaf})")

finally:
    db.close()

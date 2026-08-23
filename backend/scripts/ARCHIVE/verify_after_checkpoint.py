"""checkpoint后查询完整数据状态"""
import os, sys
from decimal import Decimal

BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

from database import SessionLocal
from models import Account, Invoice, SaleOrder, PersonalAdvance, BankTransaction, FixedAsset, Expense, Receipt
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, VATDeclaration, SurchargeDeclaration

db = SessionLocal()
try:
    acc = db.query(Account).filter(Account.id == 2).first()
    print(f"账户: id={acc.id} name={acc.name} code={acc.code} taxpayer_type={acc.taxpayer_type_l3}")

    # 各表数据计数
    tables = [
        ("invoices_out", db.query(Invoice).filter(Invoice.account_id == 2, Invoice.direction == "out").count()),
        ("invoices_in", db.query(Invoice).filter(Invoice.account_id == 2, Invoice.direction == "in").count()),
        ("sale_orders", db.query(SaleOrder).filter(SaleOrder.account_id == 2).count()),
        ("expenses", db.query(Expense).filter(Expense.account_id == 2).count()),
        ("receipts", db.query(Receipt).filter(Receipt.account_id == 2).count()),
        ("bank_transactions", db.query(BankTransaction).filter(BankTransaction.account_id == 2).count()),
        ("personal_advances", db.query(PersonalAdvance).filter(PersonalAdvance.account_id == 2).count()),
        ("fixed_assets", db.query(FixedAsset).filter(FixedAsset.account_id == 2).count()),
        ("account_moves", db.query(AccountMove).filter(AccountMove.ledger_id == 2).count()),
        ("vat_declarations", db.query(VATDeclaration).filter(VATDeclaration.account_id == 2).count()),
        ("surcharge_declarations", db.query(SurchargeDeclaration).filter(SurchargeDeclaration.account_id == 2).count()),
    ]
    print("\n各表数据计数:")
    for name, count in tables:
        print(f"  {name}: {count}")

    # 列出所有发票
    print("\n销项发票:")
    invs = db.query(Invoice).filter(Invoice.account_id == 2, Invoice.direction == "out").order_by(Invoice.issue_date_l1).all()
    for inv in invs:
        print(f"  {inv.issue_date_l1} | {inv.invoice_no} | {inv.counterparty_name} | 价税={inv.amount_with_tax_l1}")

    print("\n进项发票:")
    invs = db.query(Invoice).filter(Invoice.account_id == 2, Invoice.direction == "in").order_by(Invoice.issue_date_l1).all()
    for inv in invs:
        print(f"  {inv.issue_date_l1} | {inv.invoice_no} | {inv.seller_name} | 价税={inv.amount_with_tax_l1}")

    # 6月末科目余额
    print("\n2026-06-30 科目余额:")
    accts = db.query(LedgerAccount).filter(LedgerAccount.ledger_id == 2).order_by(LedgerAccount.code).all()
    for acct in accts:
        lines = db.query(AccountMoveLine).join(AccountMove).filter(
            AccountMove.ledger_id == 2,
            AccountMoveLine.ledger_account_id == acct.id,
            AccountMove.date_l1 <= "2026-06-30",
        ).all()
        debit = sum(Decimal(str(l.debit_l2 or 0)) for l in lines)
        credit = sum(Decimal(str(l.credit_l2 or 0)) for l in lines)
        balance = debit - credit
        if balance != 0:
            print(f"  {acct.code} {acct.name}: 余额={balance}")

finally:
    db.close()

"""检查当前系统中巧游电子的所有进项发票和采购订单"""
import os
import sys
from decimal import Decimal

BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

import database
from database import SessionLocal
from models import Invoice, Product, Supplier
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from sqlalchemy.orm import joinedload

db = SessionLocal()
try:
    # 1. 所有进项发票
    print("=" * 80)
    print("巧游电子进项发票清单")
    print("=" * 80)
    invs = db.query(Invoice).filter(
        Invoice.account_id == 2,
        Invoice.direction == "in"
    ).order_by(Invoice.issue_date_l1).all()
    for inv in invs:
        print(f"  {inv.issue_date_l1} | {inv.invoice_no} | {inv.seller_name} | {inv.invoice_type} | 不含税:{inv.amount_without_tax_l1} 税:{inv.tax_amount_l1} 价税:{inv.amount_with_tax_l1}")

    # 2. 所有供应商
    print("\n" + "=" * 80)
    print("供应商清单")
    print("=" * 80)
    suppliers = db.query(Supplier).filter(Supplier.account_id == 2).all()
    for s in suppliers:
        print(f"  id={s.id} | {s.name}")

    # 3. 所有商品
    print("\n" + "=" * 80)
    print("商品清单")
    print("=" * 80)
    products = db.query(Product).filter(Product.account_id == 2).all()
    for p in products:
        print(f"  id={p.id} | {p.name} | track_inventory={p.track_inventory_l3} | 售价:{p.sale_price_l3} | 进价:{p.purchase_price_l3}")

    # 4. 检查6601管理费用 6-01~6-30 期间所有借方明细
    print("\n" + "=" * 80)
    print("6601 管理费用 6月借方明细")
    print("=" * 80)
    acct_6601 = db.query(LedgerAccount).filter(LedgerAccount.code == "6601").first()
    if acct_6601:
        lines = db.query(AccountMoveLine).join(AccountMove).filter(
            AccountMove.ledger_id == 2,
            AccountMoveLine.ledger_account_id == acct_6601.id,
            AccountMove.date_l1 >= "2026-06-01",
            AccountMove.date_l1 <= "2026-06-30",
        ).order_by(AccountMove.date_l1).all()
        total = Decimal("0")
        for line in lines:
            print(f"  {line.move.date_l1} | {line.move.name} | 借:{line.debit_l2} | {line.name or ''}")
            if line.debit_l2:
                total += Decimal(str(line.debit_l2))
        print(f"  合计: {total}")

    # 5. 检查5401主营业务成本 4-01~6-30 期间所有借方明细
    print("\n" + "=" * 80)
    print("5401 主营业务成本 Q2借方明细")
    print("=" * 80)
    acct_5401 = db.query(LedgerAccount).filter(LedgerAccount.code == "5401").first()
    if acct_5401:
        lines = db.query(AccountMoveLine).join(AccountMove).filter(
            AccountMove.ledger_id == 2,
            AccountMoveLine.ledger_account_id == acct_5401.id,
            AccountMove.date_l1 >= "2026-04-01",
            AccountMove.date_l1 <= "2026-06-30",
        ).order_by(AccountMove.date_l1).all()
        total = Decimal("0")
        for line in lines:
            print(f"  {line.move.date_l1} | {line.move.name} | 借:{line.debit_l2} | {line.name or ''}")
            if line.debit_l2:
                total += Decimal(str(line.debit_l2))
        print(f"  合计: {total}")
    else:
        print("  未找到5401科目")

finally:
    db.close()

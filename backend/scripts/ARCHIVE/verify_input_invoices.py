"""核对三张进项发票的入账情况"""
import os
import sys
from decimal import Decimal

BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

import database
from database import SessionLocal
from models import Invoice
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from sqlalchemy.orm import joinedload

db = SessionLocal()
try:
    # 查找巧游电子的所有进项发票
    invs = db.query(Invoice).filter(
        Invoice.account_id == 2,
        Invoice.direction == "in"
    ).order_by(Invoice.issue_date_l1).all()

    print("=" * 80)
    print("巧游电子进项发票清单")
    print("=" * 80)
    for inv in invs:
        print(f"\n发票号: {inv.invoice_no}")
        print(f"  类型: {inv.invoice_type}, 税率: {inv.tax_rate_l1}")
        print(f"  不含税: {inv.amount_without_tax_l1}, 税额: {inv.tax_amount_l1}, 价税合计: {inv.amount_with_tax_l1}")
        print(f"  开票日期: {inv.issue_date_l1}")
        print(f"  销方: {inv.seller_name}")
        print(f"  关联订单ID: {inv.related_order_id}, 类型: {inv.related_order_type}")

    # 查找这三张发票对应的采购订单凭证
    print("\n" + "=" * 80)
    print("进项发票对应凭证")
    print("=" * 80)
    for inv in invs:
        if inv.related_order_id:
            moves = db.query(AccountMove).filter(
                AccountMove.ledger_id == 2,
                AccountMove.source_model == "purchase_order",
                AccountMove.source_id == inv.related_order_id
            ).all()
            for m in moves:
                print(f"\n凭证: {m.name} (id={m.id})")
                print(f"  日期: {m.date_l1}, 金额: {m.amount_total_l2}")
                print(f"  source: {m.source_model}:{m.source_id}")
                lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all()
                for line in lines:
                    acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
                    code = acct.code if acct else "?"
                    print(f"    {code}  借:{line.debit_l2}  贷:{line.credit_l2}  说明:{line.name or ''}")

    # 统计6601管理费用科目明细
    print("\n" + "=" * 80)
    print("6601 管理费用科目明细（4-1 ~ 6-30）")
    print("=" * 80)
    acct_6601 = db.query(LedgerAccount).filter(LedgerAccount.code == "6601").first()
    if acct_6601:
        lines = db.query(AccountMoveLine).join(AccountMove).filter(
            AccountMove.ledger_id == 2,
            AccountMoveLine.ledger_account_id == acct_6601.id,
            AccountMove.date_l1 >= "2026-04-01",
            AccountMove.date_l1 <= "2026-06-30",
        ).order_by(AccountMove.date_l1).all()

        total_debit = Decimal("0")
        for line in lines:
            print(f"  {line.move.date_l1} | {line.move.name} | 借:{line.debit_l2} | {line.name or ''}")
            if line.debit_l2:
                total_debit += Decimal(str(line.debit_l2))
        print(f"\n6601 借方合计: {total_debit}")
    else:
        print("未找到6601科目")

finally:
    db.close()

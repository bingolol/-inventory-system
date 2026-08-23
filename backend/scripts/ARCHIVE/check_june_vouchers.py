"""检查6月所有凭证和小米专票的凭证情况"""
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

db = SessionLocal()
try:
    # 1. 查找小米专票的关联凭证
    print("=" * 80)
    print("小米专票关联凭证")
    print("=" * 80)
    inv = db.query(Invoice).filter(Invoice.invoice_no == "26117000000605776711").first()
    if inv:
        print(f"发票: {inv.invoice_no}, 关联订单类型: {inv.related_order_type}, ID: {inv.related_order_id}")
        # 查找所有source_model包含purchase的凭证
        if inv.related_order_id:
            moves = db.query(AccountMove).filter(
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
                    name = acct.name if acct else "?"
                    print(f"    {code} {name} | 借:{line.debit_l2} 贷:{line.credit_l2} | {line.name or ''}")

    # 2. 查找6月所有凭证
    print("\n" + "=" * 80)
    print("6月所有凭证")
    print("=" * 80)
    moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == 2,
        AccountMove.date_l1 >= "2026-06-01",
        AccountMove.date_l1 <= "2026-06-30",
    ).order_by(AccountMove.date_l1).all()
    print(f"共 {len(moves)} 条凭证")
    for m in moves:
        print(f"\n  {m.date_l1} | {m.name} | 金额:{m.amount_total_l2} | source:{m.source_model}:{m.source_id}")
        lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all()
        for line in lines:
            acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
            code = acct.code if acct else "?"
            print(f"    {code} | 借:{line.debit_l2} 贷:{line.credit_l2} | {line.name or ''}")

    # 3. 统计6月各科目借贷汇总
    print("\n" + "=" * 80)
    print("6月各科目借贷汇总")
    print("=" * 80)
    lines = db.query(AccountMoveLine).join(AccountMove).filter(
        AccountMove.ledger_id == 2,
        AccountMove.date_l1 >= "2026-06-01",
        AccountMove.date_l1 <= "2026-06-30",
    ).all()
    acct_summary = {}
    for line in lines:
        acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
        code = acct.code if acct else "?"
        name = acct.name if acct else "?"
        key = f"{code} {name}"
        if key not in acct_summary:
            acct_summary[key] = {"debit": Decimal("0"), "credit": Decimal("0")}
        if line.debit_l2:
            acct_summary[key]["debit"] += Decimal(str(line.debit_l2))
        if line.credit_l2:
            acct_summary[key]["credit"] += Decimal(str(line.credit_l2))
    for key in sorted(acct_summary.keys()):
        s = acct_summary[key]
        print(f"  {key} | 借:{s['debit']} 贷:{s['credit']}")

finally:
    db.close()

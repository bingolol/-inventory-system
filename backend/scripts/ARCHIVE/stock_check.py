import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from database import SessionLocal
import models as m
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, Ledger

db = SessionLocal()

# 1. StockMove
print("=== StockMove ===")
moves2 = db.query(m.StockMove).filter(m.StockMove.account_id == 2).all()
print(f"acct=2: {len(moves2)} records")
for sm in moves2:
    print(f"  id={sm.id} pid={sm.product_id} qty={sm.quantity_l1} cost={sm.total_cost_l2} move_date={sm.move_date_l1} source={sm.source_type}:{sm.source_id}")

all_m = db.query(m.StockMove).count()
print(f"Global StockMove: {all_m}")
if all_m:
    for sm in db.query(m.StockMove).limit(5).all():
        print(f"  id={sm.id} acct={sm.account_id} pid={sm.product_id} qty={sm.quantity_l1} mv_date={sm.move_date_l1}")

# 2. 1405 in ledger
print("\n=== 1405 库存商品 (acct2 ledger) ===")
acct = db.query(m.Account).filter(m.Account.id == 2).first()
ledger = db.query(Ledger).filter(Ledger.code == acct.code).first()
la1405 = db.query(LedgerAccount).filter(
    LedgerAccount.ledger_id == ledger.id,
    LedgerAccount.code == "1405"
).first()
if la1405:
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.ledger_account_id == la1405.id
    ).join(AccountMove).order_by(AccountMove.date_l1).all()
    print(f"{len(lines)} journal lines:")
    total_dr = 0
    total_cr = 0
    for l in lines:
        mv = db.query(AccountMove).filter(AccountMove.id == l.move_id).first()
        total_dr += float(l.debit_l2 or 0)
        total_cr += float(l.credit_l2 or 0)
        print(f"  move[{mv.id}] {mv.name} src={mv.source_model}:{mv.source_id} dr={l.debit_l2} cr={l.credit_l2} date={mv.date_l1} state={mv.state}")
    print(f"  sum: dr={total_dr} cr={total_cr} net={total_dr - total_cr}")

db.close()

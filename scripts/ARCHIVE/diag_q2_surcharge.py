import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from database import SessionLocal
from models_finance import (
    AccountMove, AccountMoveLine, SurchargeDeclaration,
    Ledger, LedgerAccount, LedgerAccountBalance
)

db = SessionLocal()

# 1. SurchargeDeclaration
print("=== SurchargeDeclaration ===")
for s in db.query(SurchargeDeclaration).order_by(SurchargeDeclaration.period).all():
    status = s.status or ""
    print(f"  period={s.period} urban={s.urban_construction_tax_l1} edu={s.education_surcharge_l1} local={s.local_education_surcharge_l1} total={s.total_l1} status={status}")

# 2. tax_surcharge moves
print("\n=== tax_surcharge AccountMove ===")
moves = db.query(AccountMove).filter(
    AccountMove.source_model == "tax_surcharge"
).order_by(AccountMove.id).all()

for m in moves:
    print(f"  move_id={m.id} src_id={m.source_id} rev={m.is_reversal} date={m.date_l1} state={m.state}")
    lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all()
    la_ids = [l.ledger_account_id for l in lines]
    if la_ids:
        la_map = {la.id: la.code for la in db.query(LedgerAccount).filter(LedgerAccount.id.in_(la_ids)).all()}
    else:
        la_map = {}
    for l in lines:
        code = la_map.get(l.ledger_account_id, f"LA-{l.ledger_account_id}")
        print(f"    line={l.id} acc={code} dr={l.debit_l2} cr={l.credit_l2}")

# 3. 222110 balance
print("\n=== 222110 ===")
la = db.query(LedgerAccount).filter(
    LedgerAccount.code == "222110",
).first()
if la:
    bal = db.query(LedgerAccountBalance).filter(
        LedgerAccountBalance.ledger_account_id == la.id
    ).first()
    if bal:
        print(f"  balance={bal.balance_l4} debit_total={bal.debit_total_l4} credit_total={bal.credit_total_l4}")
    else:
        print("  no balance record")

db.close()

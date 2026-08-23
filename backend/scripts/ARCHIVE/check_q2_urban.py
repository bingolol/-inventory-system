"""查 Q2 附加税申报状态和 TAX-2026-0004 凭证"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import SurchargeDeclaration, AccountMove, AccountMoveLine, LedgerAccount
from finance_integration import get_or_create_ledger_id
from operation_result import EntityType

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)

    # Q2 附加税申报
    print("=== Q2 附加税申报 (period=2026-Q2) ===")
    decl = db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == 2,
        SurchargeDeclaration.period == "2026-Q2",
    ).first()
    if decl:
        print(f"  id={decl.id}, period={decl.period}, status={decl.status}")
        print(f"  urban={decl.urban_construction_tax_l1}, edu={decl.education_surcharge_l1}, "
              f"local_edu={decl.local_education_surcharge_l1}, total={decl.total_l1}")
        print(f"  notes={decl.notes}")

    # TAX-2026-0004 凭证
    print("\n=== TAX-2026-0004 (move_id=66) 及其冲红 (move_id=80) ===")
    for mid in [66, 80]:
        m = db.query(AccountMove).filter(AccountMove.id == mid).first()
        if m:
            print(f"\n  move id={m.id}, name={m.name}, date={m.date_l1}, "
                  f"source={m.source_model}/{m.source_id}, is_reversal={m.is_reversal}")
            lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == mid).all()
            for l in lines:
                acct = db.query(LedgerAccount).filter(LedgerAccount.id == l.ledger_account_id).first()
                print(f"    {acct.code} {acct.name}: 借={l.debit_l2} 贷={l.credit_l2}")

    # 查所有 Q2 相关的 tax_surcharge 凭证
    print("\n=== 所有 Q2 (2026-Q2) 相关的 tax_surcharge 凭证 ===")
    # Q2 的 source_id = period_hash("2026-Q2", "surcharge")
    from utils.period import period_hash
    q2_hash = period_hash("2026-Q2", "surcharge")
    print(f"  Q2 surcharge hash = {q2_hash}")
    moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == EntityType.TAX_SURCHARGE,
        AccountMove.source_id == q2_hash,
    ).order_by(AccountMove.id).all()
    for m in moves:
        print(f"  move id={m.id}, name={m.name}, date={m.date_l1}, is_reversal={m.is_reversal}")

    # 也查一下 source_id=2733954185188376369 是什么
    print(f"\n=== source_id=2733954185188376369 的凭证（TAX-2026-0004）===")
    print(f"  period_hash('2026-Q2','surcharge') = {period_hash('2026-Q2', 'surcharge')}")
    print(f"  period_hash('2026-06','surcharge') = {period_hash('2026-06', 'surcharge')}")
    print(f"  2733954185188376369 对应哪个？")

finally:
    db.close()

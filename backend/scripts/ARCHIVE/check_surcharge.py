"""检查 6 月附加税申报状态"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
import models
from models_finance import SurchargeDeclaration, LedgerAccount, AccountMoveLine
from datetime import date

db = SessionLocal()
try:
    # 查询所有附加税申报
    print("=== 所有附加税申报 ===")
    decls = db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == 2,
    ).order_by(SurchargeDeclaration.id).all()
    for d in decls:
        print(f"\n  id={d.id}, period={d.period}, status={d.status}")
        print(f"    vat_declaration_id={d.vat_declaration_id}")
        print(f"    urban_construction_tax_l1={d.urban_construction_tax_l1}")
        print(f"    education_surcharge_l1={d.education_surcharge_l1}")
        print(f"    local_education_surcharge_l1={d.local_education_surcharge_l1}")
        print(f"    total={d.total_l1}")
        print(f"    notes={d.notes}")

    # 查 222110/222111/222112 科目余额
    print("\n=== 附加税相关科目余额 ===")
    ledger_id = 2
    for code in ["222110", "222111", "222112"]:
        acct = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id,
            LedgerAccount.code == code,
        ).first()
        if acct:
            lines = db.query(AccountMoveLine).filter(
                AccountMoveLine.ledger_account_id == acct.id,
            ).all()
            debit = sum((l.debit_l2 or 0) for l in lines)
            credit = sum((l.credit_l2 or 0) for l in lines)
            print(f"  {code} {acct.name}: 借={debit} 贷={credit} 余额={debit-credit}")

finally:
    db.close()

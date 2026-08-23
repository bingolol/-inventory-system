"""确认 SurchargeDeclaration id=5 与其凭证 source_id 的对应关系"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import SurchargeDeclaration, AccountMove
from finance_integration import get_or_create_ledger_id
from operation_result import EntityType

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)

    # 1. 列出所有 SurchargeDeclaration
    print("=== 所有 SurchargeDeclaration ===")
    decls = db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == 2,
    ).order_by(SurchargeDeclaration.id).all()
    for d in decls:
        print(f"  id={d.id}, period={d.period}, status={d.status}, total={d.total_l1}, "
              f"vat_declaration_id={d.vat_declaration_id}, notes={(d.notes or '')[:80]}")

    # 2. 列出所有 tax_surcharge 凭证
    print("\n=== 所有 tax_surcharge 凭证 ===")
    moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == EntityType.TAX_SURCHARGE,
    ).order_by(AccountMove.id).all()
    for m in moves:
        print(f"  move id={m.id}, name={m.name}, date={m.date_l1}, "
              f"source_id={m.source_id}, is_reversal={m.is_reversal}")

    # 3. 重点：SurchargeDeclaration id=5 对应的凭证 source_id
    print("\n=== SurchargeDeclaration id=5 详情 ===")
    d5 = db.query(SurchargeDeclaration).filter(SurchargeDeclaration.id == 5).first()
    if d5:
        print(f"  id=5, period={d5.period}, status={d5.status}")
        print(f"  urban={d5.urban_construction_tax_l1}, education={d5.education_surcharge_l1}, "
              f"local_education={d5.local_education_surcharge_l1}, total={d5.total_l1}")
        print(f"  vat_declaration_id={d5.vat_declaration_id}")

finally:
    db.close()

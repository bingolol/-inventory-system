"""查看 6 月月结状态"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
import models
from models_finance import AccountMove, LedgerAccount
from operation_result import EntityType

db = SessionLocal()
try:
    from finance_integration import get_or_create_ledger_id
    ledger_id = get_or_create_ledger_id(db, 2)

    # 查看月结凭证
    print("=== 6 月月结相关凭证 ===")
    close_moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.move_type.in_([EntityType.PERIOD_CLOSE, EntityType.YEAR_CLOSE,
                                    EntityType.VAT_TRANSFER_OUT, EntityType.TAX_SURCHARGE,
                                    EntityType.TAX_INCOME, EntityType.TAX_INCOME_REVERSAL,
                                    EntityType.VAT_EXEMPTION]),
    ).filter(
        AccountMove.date_l1 >= "2026-06-01",
        AccountMove.date_l1 <= "2026-06-30",
    ).order_by(AccountMove.id).all()

    for m in close_moves:
        print(f"  Move id={m.id}, name={m.name}, type={m.move_type}, date={m.date_l1}, "
              f"is_reversal={m.is_reversal}, source_model={m.source_model}, source_id={m.source_id}")
        for line in m.line_ids:
            acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
            print(f"    {acct.code}: D={line.debit_l2} C={line.credit_l2}")

    # 查看 PeriodClose 记录
    print("\n=== PeriodClose 记录 ===")
    try:
        from models_finance import PeriodClose
        closes = db.query(PeriodClose).filter(PeriodClose.account_id == 2).all()
        for c in closes:
            print(f"  id={c.id}, period={c.period}, closed_at={c.closed_at}")
    except ImportError:
        print("  PeriodClose 模型不存在")

    # 查看月结状态（可能存在 accounts 表的字段中）
    print("\n=== Account 月结状态 ===")
    acc = db.query(models.Account).filter(models.Account.id == 2).first()
    if acc:
        print(f"  id={acc.id}, name={acc.name}, taxpayer_type={acc.taxpayer_type_l3}")
        # 查看是否有月结相关字段
        for col in acc.__table__.columns:
            if 'close' in col.name.lower() or 'period' in col.name.lower() or 'lock' in col.name.lower():
                print(f"    {col.name} = {getattr(acc, col.name)}")

    # 查看 VATDeclaration
    print("\n=== VATDeclaration 记录 ===")
    try:
        from models import VATDeclaration
        decls = db.query(VATDeclaration).filter(VATDeclaration.account_id == 2).all()
        for d in decls:
            print(f"  id={d.id}, period={d.period}, taxpayer_type={d.taxpayer_type}, "
                  f"output_vat={d.output_vat}, input_vat={d.input_vat}, "
                  f"is_reversed={d.is_reversed if hasattr(d, 'is_reversed') else 'N/A'}")
    except Exception as e:
        print(f"  {e}")

    # 查看 SurchargeDeclaration
    print("\n=== SurchargeDeclaration 记录 ===")
    try:
        from models import SurchargeDeclaration
        decls = db.query(SurchargeDeclaration).filter(SurchargeDeclaration.account_id == 2).all()
        for d in decls:
            print(f"  id={d.id}, period={d.period}, "
                  f"urban={d.urban_construction_tax_l1}, edu={d.education_surcharge_l1}, "
                  f"local_edu={d.local_education_surcharge_l1}")
    except Exception as e:
        print(f"  {e}")

finally:
    db.close()

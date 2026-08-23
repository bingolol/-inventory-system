"""检查小米专票认证状态 + 6 月进项发票"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
import models
from datetime import date

db = SessionLocal()
try:
    # 查询 6 月所有进项发票
    print("=== 6 月进项发票（direction=in）===")
    invs = db.query(models.Invoice).filter(
        models.Invoice.account_id == 2,
        models.Invoice.direction == "in",
        models.Invoice.issue_date_l1 >= date(2026, 6, 1),
        models.Invoice.issue_date_l1 <= date(2026, 6, 30),
        models.Invoice.is_reversed == False,
    ).all()
    for inv in invs:
        print(f"\n  Invoice id={inv.id}, no={inv.invoice_no}")
        print(f"    invoice_type={inv.invoice_type}")
        print(f"    issue_date={inv.issue_date_l1}")
        print(f"    amount_without_tax={inv.amount_without_tax_l1}")
        print(f"    tax_amount={inv.tax_amount_l1}")
        print(f"    amount_with_tax={inv.amount_with_tax_l1}")
        print(f"    counterparty={inv.counterparty_name}")
        print(f"    certification_status={inv.certification_status_l3}")
        print(f"    certification_date={inv.certification_date_l3}")
        print(f"    is_reversed={inv.is_reversed}")

    # 查询 VATDeclaration id=5
    print("\n=== VATDeclaration id=5 ===")
    decl = db.query(models.VATDeclaration).filter(models.VATDeclaration.id == 5).first()
    if decl:
        print(f"  period={decl.period}, taxpayer_type={decl.taxpayer_type}")
        print(f"  output_vat={decl.output_vat}, input_vat={decl.input_vat}")
        print(f"  vat_payable_l1={decl.vat_payable_l1}, carry_forward_l1={decl.carry_forward_l1}")

finally:
    db.close()

"""批量录入 3 张发票：京东工业品普票、成都京东普票、销售发票"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal, _request_write_perm
from commands.base import dispatch
from commands.orders import CreateInvoice

db = SessionLocal()
_request_write_perm.set(True)

try:
    # ── 1. 京东工业品普票 6-23（安全带，private_advance，普票不抵扣）──
    print("=" * 60)
    print("1. 录入京东工业品普票 6-23")
    inv1 = dispatch(CreateInvoice(
        account_id=2, operator="陈洪亮",
        invoice_no="26117000000919330358",
        direction="in", invoice_type="ordinary",
        tax_rate=Decimal("0.13"),
        amount_without_tax=Decimal("37.15"),
        tax_amount=Decimal("4.83"),
        amount_with_tax=Decimal("41.98"),
        counterparty_name="北京京东工业品贸易有限公司",
        seller_name="北京京东工业品贸易有限公司",
        buyer_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        issue_date="2026-06-23",
        purchase_order_action="auto_create",
        payment_method="private_advance",
        notes="购买五点式安全带，陈洪亮垫付",
        items=[{"product_id": 17, "quantity": 1,
                "unit_price": "37.15", "tax_rate": "0.13"}],
    ), db)
    db.commit()
    print(f"  Invoice id={inv1.id}, no={inv1.invoice_no}, amount={inv1.amount_with_tax_l1}")
    print(f"  related_order_type={inv1.related_order_type}, related_order_id={inv1.related_order_id}")

    # ── 2. 成都京东普票 6-02（定时器，private_advance，普票不抵扣）──
    print("\n" + "=" * 60)
    print("2. 录入成都京东普票 6-02")
    inv2 = dispatch(CreateInvoice(
        account_id=2, operator="陈洪亮",
        invoice_no="26517000000432107562",
        direction="in", invoice_type="ordinary",
        tax_rate=Decimal("0.13"),
        amount_without_tax=Decimal("24.67"),
        tax_amount=Decimal("3.21"),
        amount_with_tax=Decimal("27.88"),
        counterparty_name="成都京东世纪贸易有限公司",
        seller_name="成都京东世纪贸易有限公司",
        buyer_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        issue_date="2026-06-02",
        purchase_order_action="auto_create",
        payment_method="private_advance",
        notes="购买德力西定时器插座，陈洪亮垫付",
        items=[{"product_id": 18, "quantity": 1,
                "unit_price": "24.67", "tax_rate": "0.13"}],
    ), db)
    db.commit()
    print(f"  Invoice id={inv2.id}, no={inv2.invoice_no}, amount={inv2.amount_with_tax_l1}")
    print(f"  related_order_type={inv2.related_order_type}, related_order_id={inv2.related_order_id}")

    # ── 3. 销售发票 6-17（信息系统服务，销项，专票）──
    print("\n" + "=" * 60)
    print("3. 录入销售发票 6-17（联通公司）")
    inv3 = dispatch(CreateInvoice(
        account_id=2, operator="陈洪亮",
        invoice_no="26512000002552768881",
        direction="out", invoice_type="special",
        tax_rate=Decimal("0.06"),
        amount_without_tax=Decimal("20600"),
        tax_amount=Decimal("1236"),
        amount_with_tax=Decimal("21836"),
        counterparty_name="中国联合网络通信有限公司宜宾市分公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="中国联合网络通信有限公司宜宾市分公司",
        issue_date="2026-06-17",
        sale_order_action="auto_create",
        notes="信息系统服务，6% 税率",
        items=[{"product_id": 15, "quantity": 1,
                "unit_price": "20600", "tax_rate": "0.06"}],
    ), db)
    db.commit()
    print(f"  Invoice id={inv3.id}, no={inv3.invoice_no}, amount={inv3.amount_with_tax_l1}")
    print(f"  related_order_type={inv3.related_order_type}, related_order_id={inv3.related_order_id}")

    # ── 验证凭证 ──
    print("\n" + "=" * 60)
    print("=== 验证凭证 ===")
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    from finance_integration import get_or_create_ledger_id
    ledger_id = get_or_create_ledger_id(db, 2)

    for inv, label in [(inv1, "京东工业品"), (inv2, "成都京东"), (inv3, "销售联通")]:
        print(f"\n--- {label} (Invoice id={inv.id}) ---")
        moves = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_model == inv.related_order_type,
            AccountMove.source_id == inv.related_order_id,
            AccountMove.is_reversal == False,
        ).all()
        for m in moves:
            print(f"  Move id={m.id}, name={m.name}, type={m.move_type}")
            for line in m.line_ids:
                acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
                print(f"    {acct.code} {acct.name}: D={line.debit_l2} C={line.credit_l2}")

    # 查询销售单 ID（用于后续收款）
    import models
    sale_order = db.query(models.SaleOrder).filter(
        models.SaleOrder.account_id == 2,
        models.SaleOrder.id == inv3.related_order_id,
    ).first()
    if sale_order:
        print(f"\n销售单 id={sale_order.id}, order_no={sale_order.order_no}, total={sale_order.total_price_l1}")

finally:
    db.close()

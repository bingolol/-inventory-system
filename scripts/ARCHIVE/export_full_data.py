"""导出巧游电子完整业务数据和报表用于生成md文档"""
import os
import sys
from decimal import Decimal
from datetime import datetime

BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

import database
from database import SessionLocal
from models import (Account, BankAccount, Product, Customer, Supplier,
                    Invoice, SaleOrder, PurchaseOrder, Expense, Receipt,
                    Payment, BankTransaction, PersonalAdvance, FixedAsset)
from models_finance import (AccountMove, AccountMoveLine, LedgerAccount,
                            VATDeclaration, SurchargeDeclaration)
from sqlalchemy.orm import joinedload

db = SessionLocal()
try:
    print("=" * 80)
    print("巧游电子科技有限公司 完整业务数据导出")
    print("=" * 80)

    # 1. 账户信息
    acc = db.query(Account).filter(Account.id == 2).first()
    print(f"\n## 账户信息")
    print(f"  名称: {acc.name}")
    print(f"  纳税人类型: {acc.taxpayer_type_l3}")
    print(f"  纳税人识别号: {acc.taxpayer_id_l1}")
    print(f"  纳税人名称: {acc.taxpayer_name_l1}")

    # 2. 银行账户
    bas = db.query(BankAccount).filter(BankAccount.account_id == 2).all()
    print(f"\n## 银行账户")
    for ba in bas:
        print(f"  id={ba.id} {ba.bank_name} {ba.account_number}")

    # 3. 商品清单
    print(f"\n## 商品清单")
    products = db.query(Product).filter(Product.account_id == 2).order_by(Product.id).all()
    for p in products:
        print(f"  id={p.id} | {p.name} | unit={p.unit} | track_inv={p.track_inventory_l3} | 售价={p.sale_price_l3} | 进价={p.purchase_price_l3}")

    # 4. 客户和供应商
    print(f"\n## 客户")
    customers = db.query(Customer).filter(Customer.account_id == 2).all()
    for c in customers:
        print(f"  id={c.id} | {c.name}")
    print(f"\n## 供应商")
    suppliers = db.query(Supplier).filter(Supplier.account_id == 2).all()
    for s in suppliers:
        print(f"  id={s.id} | {s.name}")

    # 5. 销售发票
    print(f"\n## 销项发票")
    invs_out = db.query(Invoice).filter(Invoice.account_id == 2, Invoice.direction == "out").order_by(Invoice.issue_date_l1).all()
    for inv in invs_out:
        print(f"  {inv.issue_date_l1} | {inv.invoice_no} | {inv.invoice_type} | {inv.counterparty_name} | 不含税={inv.amount_without_tax_l1} 税={inv.tax_amount_l1} 价税={inv.amount_with_tax_l1}")

    # 6. 进项发票
    print(f"\n## 进项发票")
    invs_in = db.query(Invoice).filter(Invoice.account_id == 2, Invoice.direction == "in").order_by(Invoice.issue_date_l1).all()
    for inv in invs_in:
        print(f"  {inv.issue_date_l1} | {inv.invoice_no} | {inv.invoice_type} | {inv.seller_name} | 不含税={inv.amount_without_tax_l1} 税={inv.tax_amount_l1} 价税={inv.amount_with_tax_l1}")

    # 7. 销售订单
    print(f"\n## 销售订单")
    sos = db.query(SaleOrder).filter(SaleOrder.account_id == 2).order_by(SaleOrder.id).all()
    for so in sos:
        print(f"  id={so.id} | {so.order_no} | {so.sale_date_l1} | 客户={so.customer_id} | 金额={so.total_price_l1} | 状态={so.status}")

    # 8. 采购订单
    print(f"\n## 采购订单")
    pos = db.query(PurchaseOrder).filter(PurchaseOrder.account_id == 2).order_by(PurchaseOrder.id).all()
    for po in pos:
        print(f"  id={po.id} | {po.order_no} | {po.purchase_date_l1} | 供应商={po.supplier_id} | 金额={po.total_price_l1} | 状态={po.status}")

    # 9. 费用
    print(f"\n## 费用")
    expenses = db.query(Expense).filter(Expense.account_id == 2).order_by(Expense.id).all()
    for e in expenses:
        print(f"  id={e.id} | {e.expense_date_l1} | {e.category} | 金额={e.amount_l1} | 描述={e.description}")

    # 10. 收款
    print(f"\n## 收款")
    receipts = db.query(Receipt).filter(Receipt.account_id == 2).order_by(Receipt.id).all()
    for r in receipts:
        print(f"  id={r.id} | {r.receipt_date} | 类型={r.receipt_type} | 金额={r.amount_l2} | 银行={r.bank_account_id}")

    # 11. 银行交易
    print(f"\n## 银行交易")
    bts = db.query(BankTransaction).filter(BankTransaction.account_id == 2).order_by(BankTransaction.transaction_date).all()
    for bt in bts:
        print(f"  id={bt.id} | {bt.transaction_date} | 类型={bt.transaction_type} | 借={bt.debit_l2} 贷={bt.credit_l2} | {bt.description}")

    # 12. 个人垫付
    print(f"\n## 个人垫付")
    pas = db.query(PersonalAdvance).filter(PersonalAdvance.account_id == 2).order_by(PersonalAdvance.id).all()
    for pa in pas:
        print(f"  id={pa.id} | {pa.advance_date} | 借方={pa.debit_account_code} | 金额={pa.amount_l2} | 说明={pa.description}")

    # 13. 固定资产
    print(f"\n## 固定资产")
    fas = db.query(FixedAsset).filter(FixedAsset.account_id == 2).order_by(FixedAsset.id).all()
    for fa in fas:
        print(f"  id={fa.id} | {fa.asset_name} | 原值={fa.original_cost_l2} | 残值率={fa.residual_rate} | 折旧月数={fa.useful_life_months} | 累计折旧={fa.accumulated_depreciation_l2}")

    # 14. 税务申报
    print(f"\n## 增值税申报")
    vatds = db.query(VATDeclaration).filter(VATDeclaration.account_id == 2).order_by(VATDeclaration.id).all()
    for v in vatds:
        print(f"  id={v.id} | period={v.period} | 类型={v.taxpayer_type} | 销项={v.output_tax_l1} | 进项={v.input_tax_l1} | 应纳={v.tax_due} | 状态={v.status}")

    print(f"\n## 附加税申报")
    sds = db.query(SurchargeDeclaration).filter(SurchargeDeclaration.account_id == 2).order_by(SurchargeDeclaration.id).all()
    for s in sds:
        print(f"  id={s.id} | period={s.period} | 城建税={s.urban_construction_tax_l1} | 教育={s.education_surcharge_l1} | 地方教育={s.local_education_surcharge_l1} | 状态={s.status}")

    # 15. 6月所有凭证
    print(f"\n## 6月所有凭证")
    moves6 = db.query(AccountMove).filter(
        AccountMove.ledger_id == 2,
        AccountMove.date_l1 >= "2026-06-01",
        AccountMove.date_l1 <= "2026-06-30",
    ).order_by(AccountMove.date_l1, AccountMove.id).all()
    for m in moves6:
        print(f"\n  凭证 {m.name} (id={m.id})")
        print(f"    日期={m.date_l1} | 金额={m.amount_total_l2} | source={m.source_model}:{m.source_id} | is_reversal={m.is_reversal}")
        lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all()
        for line in lines:
            acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
            code = acct.code if acct else "?"
            name = acct.name if acct else "?"
            print(f"      {code} {name} | 借:{line.debit_l2} 贷:{line.credit_l2} | {line.name or ''}")

    # 16. 6月末各科目余额
    print(f"\n## 2026-06-30 各科目余额")
    accts = db.query(LedgerAccount).filter(LedgerAccount.ledger_id == 2).order_by(LedgerAccount.code).all()
    for acct in accts:
        lines = db.query(AccountMoveLine).join(AccountMove).filter(
            AccountMove.ledger_id == 2,
            AccountMoveLine.ledger_account_id == acct.id,
            AccountMove.date_l1 <= "2026-06-30",
        ).all()
        debit = sum(Decimal(str(l.debit_l2 or 0)) for l in lines)
        credit = sum(Decimal(str(l.credit_l2 or 0)) for l in lines)
        if debit != 0 or credit != 0:
            balance = debit - credit
            print(f"  {acct.code} {acct.name} | 借方累计={debit} 贷方累计={credit} | 余额={balance}({'借' if balance > 0 else '贷' if balance < 0 else '平'})")

finally:
    db.close()

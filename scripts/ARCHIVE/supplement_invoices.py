"""
补录2张缺失的进项发票（京东工业普票+成都京东普票）
步骤：
1. 冲红6月月结
2. 补录成都京东普票27.88（6-02，管理费用-自用）
3. 补录京东工业普票41.98（6-23，管理费用-劳保用品）
4. 重做6月月结
"""
import os
import sys
from datetime import datetime
from decimal import Decimal

BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

import database
database._request_write_perm.set(True)

from database import SessionLocal
from uow import unit_of_work
from commands.base import dispatch
from commands import CreateInvoice, MonthEndClose
from models import Account, Product
from models_finance import AccountMove
from finance_integration import reverse_journal

ACCOUNT_ID = 2
OPERATOR = "supplement_script"

def log(msg, level="INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{level}] {msg}")

def get_product_by_name(db, name):
    return db.query(Product).filter(Product.account_id == ACCOUNT_ID, Product.name == name).first()

def create_invoice_in(db, invoice_no, invoice_type, tax_rate, amount_with_tax, tax_amount,
                      counterparty_name, seller_name, buyer_name, issue_date,
                      product_id, quantity=1, payment_method="company", notes="", unit_price=None):
    """创建进项发票（direction=in）"""
    if unit_price is None:
        unit_price = (Decimal(str(amount_with_tax)) - Decimal(str(tax_amount))) / quantity
    cmd = CreateInvoice(
        account_id=ACCOUNT_ID,
        operator=OPERATOR,
        invoice_no=invoice_no,
        direction="in",
        invoice_type=invoice_type,
        tax_rate=Decimal(str(tax_rate)),
        amount_without_tax=Decimal(str(amount_with_tax)) - Decimal(str(tax_amount)),
        tax_amount=Decimal(str(tax_amount)),
        amount_with_tax=Decimal(str(amount_with_tax)),
        counterparty_name=counterparty_name,
        seller_name=seller_name,
        buyer_name=buyer_name,
        issue_date=issue_date,
        items=[{"product_id": product_id, "quantity": quantity, "unit_price": str(unit_price), "tax_rate": str(tax_rate)}],
        purchase_order_action="auto_create",
        payment_method=payment_method,
        notes=notes,
    )
    return dispatch(cmd, db)


def run(db):
    # Step 1: 冲红6月月结
    log("=" * 60)
    log("Step 1: 冲红6月月结")
    log("=" * 60)

    close_moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ACCOUNT_ID,
        AccountMove.source_model == "period_close",
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).all()

    for m in close_moves:
        log(f"  找到月结凭证: {m.name} (id={m.id}, date={m.date_l1}, source_id={m.source_id})")

    if close_moves:
        source_id = close_moves[0].source_id
        log(f"  冲红 source_id={source_id}")
        result = reverse_journal(db, ACCOUNT_ID, "period_close", source_id, force=True)
        if result:
            log(f"  冲红成功: {result.name}")
        else:
            log("  冲红返回None（可能已经冲红过）", "WARN")

    # Step 2: 补录成都京东普票（6-02，定时器27.88）
    log("=" * 60)
    log("Step 2: 补录成都京东普票（6-02，定时器27.88）")
    log("=" * 60)

    p_timer = get_product_by_name(db, "定时器-成都京东")
    if not p_timer:
        log("  商品'定时器-成都京东'不存在！", "ERROR")
        return

    result = create_invoice_in(db,
        invoice_no="26517000000432107562",
        invoice_type="ordinary",
        tax_rate=0.13,
        amount_with_tax=27.88,
        tax_amount=3.21,
        counterparty_name="成都京东世纪贸易有限公司",
        seller_name="成都京东世纪贸易有限公司",
        buyer_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        issue_date="2026-06-02",
        product_id=p_timer.id,
        payment_method="private_advance",
        notes="德力西定时器 自用 普票不抵扣全额进成本",
    )
    log(f"  成都京东普票录入完成: {result}")

    # Step 3: 补录京东工业普票（6-23，安全带41.98）
    log("=" * 60)
    log("Step 3: 补录京东工业普票（6-23，安全带41.98）")
    log("=" * 60)

    p_belt = get_product_by_name(db, "安全带-京东工业")
    if not p_belt:
        log("  商品'安全带-京东工业'不存在！", "ERROR")
        return

    result = create_invoice_in(db,
        invoice_no="26117000000919330358",
        invoice_type="ordinary",
        tax_rate=0.13,
        amount_with_tax=41.98,
        tax_amount=4.83,
        counterparty_name="北京京东工业品贸易有限公司",
        seller_name="北京京东工业品贸易有限公司",
        buyer_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        issue_date="2026-06-23",
        product_id=p_belt.id,
        payment_method="private_advance",
        notes="五点式安全带 劳保用品 普票不抵扣全额进成本",
    )
    log(f"  京东工业普票录入完成: {result}")

    # Step 4: 重做6月月结
    log("=" * 60)
    log("Step 4: 重做6月月结")
    log("=" * 60)

    cmd = MonthEndClose(account_id=ACCOUNT_ID, operator=OPERATOR, period="2026-06", force=True)
    result = dispatch(cmd, db)
    log(f"  6月月结完成: {result}")

    log("=" * 60)
    log("全部完成！")
    log("=" * 60)


if __name__ == "__main__":
    db = SessionLocal()
    try:
        with unit_of_work(db):
            run(db)
    except Exception as e:
        log(f"错误: {e}", "ERROR")
        import traceback
        traceback.print_exc()
    finally:
        db.close()

"""直接用 dispatch 录入收款 + 银行利息"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from datetime import datetime
from database import SessionLocal, _request_write_perm
import models
from models_finance import AccountMove, LedgerAccount
from finance_integration import get_or_create_ledger_id
from operation_result import EntityType
from commands.base import dispatch
from commands.cash_commands import CreateReceipt
from commands.bank_commands import CreateBankEntry
from schemas.receipt import ReceiptCreate

db = SessionLocal()
_request_write_perm.set(True)

try:
    ledger_id = get_or_create_ledger_id(db, 2)

    # ── 1. 收款 21836（联通）──
    print("=== 1. 录入收款 21836（联通 6-21）===")
    existing_receipt = db.query(models.Receipt).filter(
        models.Receipt.account_id == 2,
        models.Receipt.related_entity_id == 8,
    ).first()
    if existing_receipt:
        print(f"  已存在 Receipt id={existing_receipt.id}")
    else:
        result = dispatch(CreateReceipt(
            account_id=2, operator="陈洪亮",
            data=ReceiptCreate(
                receipt_type="sale",
                related_entity_type="sale_order",
                related_entity_id=8,
                amount=Decimal("21836"),
                receipt_method="company",
                receipt_date=datetime(2026, 6, 21),
                bank_account_id=1,
                description="联通公司支付信息系统服务费",
            ),
        ), db)
        db.commit()
        rid = result.entity_id if hasattr(result, 'entity_id') else result.get('entity_id')
        print(f"  Receipt id={rid}")

    # ── 2. 银行利息 1.23 ──
    print("\n=== 2. 录入银行利息 1.23（6-21）===")
    existing_interest = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.move_type == EntityType.BANK_FEE_ENTRY,
        AccountMove.date_l1 == "2026-06-21",
        AccountMove.is_reversal == False,
    ).first()
    if existing_interest:
        print(f"  已存在 BankEntry Move id={existing_interest.id}")
    else:
        result = dispatch(CreateBankEntry(
            account_id=2, operator="陈洪亮",
            entry_type="interest_income",
            amount=1.23,
            transaction_date="2026-06-21",
            bank_account_id=1,
            description="银行存款利息收入",
        ), db)
        db.commit()
        bid = result.entity_id if hasattr(result, 'entity_id') else result.get('entity_id')
        print(f"  BankEntry id={bid}")

    # ── 3. 验证凭证 ──
    print("\n=== 3. 验证凭证 ===")
    receipts = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == EntityType.RECEIPT,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).limit(3).all()
    print("--- 收款凭证 ---")
    for m in receipts:
        print(f"  Move id={m.id}, name={m.name}, date={m.date_l1}")
        for line in m.line_ids:
            acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
            print(f"    {acct.code} {acct.name}: D={line.debit_l2} C={line.credit_l2}")

    interests = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.move_type == EntityType.BANK_FEE_ENTRY,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).limit(3).all()
    print("\n--- 银行利息凭证 ---")
    for m in interests:
        print(f"  Move id={m.id}, name={m.name}, date={m.date_l1}")
        for line in m.line_ids:
            acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
            print(f"    {acct.code} {acct.name}: D={line.debit_l2} C={line.credit_l2}")

finally:
    db.close()

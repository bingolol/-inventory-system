"""录入销售佣金 3500 + 验证所有 3 笔费用凭证"""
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
from commands.cash_commands import CreateExpense
from schemas.expense import ExpenseCreate

db = SessionLocal()
_request_write_perm.set(True)

try:
    # 录入销售佣金 3500（销售费用-其他）
    print("=== 录入销售佣金 3500（销售费用-其他）===")
    existing = db.query(models.Expense).filter(
        models.Expense.account_id == 2,
        models.Expense.category == "其他",
        models.Expense.amount_l1 == Decimal("3500"),
        models.Expense.description.like("%销售佣金%"),
    ).first()
    if existing:
        print(f"  已存在 Expense id={existing.id}")
        e3 = existing
    else:
        result = dispatch(CreateExpense(
            account_id=2, operator="陈洪亮",
            expense=ExpenseCreate(
                category="其他",
                amount=Decimal("3500"),
                expense_date=datetime(2026, 6, 17),
                description="销售佣金（白条无发票，超过合同金额5%限额1091.80元，全额调增）",
                functional_category="销售费用",
                payment_method="private_advance",
            ),
        ), db)
        db.commit()
        e3_id = result.entity_id if hasattr(result, 'entity_id') else result.get('entity_id')
        e3 = db.query(models.Expense).filter(models.Expense.id == e3_id).first()
        print(f"  新建 Expense id={e3.id}")

    # 验证所有 3 笔费用凭证
    print("\n=== 验证所有费用凭证 ===")
    ledger_id = get_or_create_ledger_id(db, 2)
    expenses = db.query(models.Expense).filter(
        models.Expense.account_id == 2,
        models.Expense.expense_date_l1 >= datetime(2026, 6, 17),
        models.Expense.expense_date_l1 < datetime(2026, 6, 18),
    ).all()
    for e in expenses:
        print(f"\n--- Expense id={e.id} ({e.functional_category}-{e.category} {e.amount_l1}) ---")
        moves = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_model == EntityType.EXPENSE,
            AccountMove.source_id == e.id,
            AccountMove.is_reversal == False,
        ).all()
        for m in moves:
            print(f"  Move id={m.id}, name={m.name}")
            for line in m.line_ids:
                acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
                print(f"    {acct.code} {acct.name}: D={line.debit_l2} C={line.credit_l2}")

finally:
    db.close()

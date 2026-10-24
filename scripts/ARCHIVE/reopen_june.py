"""反月结 6 月 + 录入 3 笔白条费用"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal, _request_write_perm
import models
from models_finance import AccountMove, AccountPeriod, LedgerAccount
from engine_finance import FinanceEngine
from finance_integration import reverse_journal, get_or_create_ledger_id
from operation_result import EntityType
from commands.base import dispatch
from commands.cash_commands import CreateExpense
from schemas.expense import ExpenseCreate
from datetime import datetime

db = SessionLocal()
_request_write_perm.set(True)

try:
    ledger_id = get_or_create_ledger_id(db, 2)

    # ── 1. 反月结：冲红 period_close id=67, id=69 + 附加税 id=66 ──
    print("=== 1. 反月结 6 月 ===")
    for mid in [66, 67, 69]:
        m = db.query(AccountMove).filter(AccountMove.id == mid).first()
        if not m:
            print(f"  Move id={mid} 不存在，跳过")
            continue
        # 检查是否已有冲红
        existing_rev = db.query(AccountMove).filter(
            AccountMove.reversed_entry_id == mid,
            AccountMove.is_reversal == True,
        ).first()
        if existing_rev:
            print(f"  Move id={mid} 已有冲红 id={existing_rev.id}，跳过")
            continue
        # 用 reverse_journal 冲红
        sm = m.source_model
        si = m.source_id
        if sm and si is not None:
            try:
                rev = reverse_journal(db, 2, sm, si, force=True)
                db.commit()
                print(f"  Move id={mid} 冲红成功 → id={rev.id}")
            except Exception as e:
                db.rollback()
                print(f"  Move id={mid} 冲红失败: {e}")
        else:
            print(f"  Move id={mid} 无 source_model/source_id，跳过")

    # 重置 AccountPeriod 状态
    period = db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == ledger_id,
        AccountPeriod.name == "2026-06",
    ).first()
    if period:
        period.state = "draft"
        period.cost_closed = False
        period.profit_closed = False
        db.commit()
        print(f"  AccountPeriod 2026-06 重置为 draft")
    else:
        print(f"  AccountPeriod 2026-06 不存在")

    # ── 2. 录入 3 笔白条费用（先检查是否已存在，避免重复）──
    print("\n=== 2. 录入白条费用 ===")

    def find_expense(category, amount, desc_keyword):
        """按关键字查找已有费用"""
        return db.query(models.Expense).filter(
            models.Expense.account_id == 2,
            models.Expense.category == category,
            models.Expense.amount_l1 == amount,
            models.Expense.description.like(f"%{desc_keyword}%"),
        ).first()

    # 设备采购 5387（管理费用-材料）
    print("--- 设备采购 5387（管理费用-材料）---")
    e1 = find_expense("材料", Decimal("5387"), "华为s110")
    if e1:
        print(f"  已存在 Expense id={e1.id}")
    else:
        e1 = dispatch(CreateExpense(
            account_id=2, operator="陈洪亮",
            expense=ExpenseCreate(
                category="材料",
                amount=Decimal("5387"),
                expense_date=datetime(2026, 6, 17),
                description="华为s110交换机3台+华为s110-16t2s交换机2台+锐捷路由器+大华录像机+希捷2T监控盘+光纤200米（白条无发票，所得税汇算清缴需调增）",
                functional_category="管理费用",
                payment_method="private_advance",
            ),
        ), db)
        db.commit()
        e1_id = e1.get('id') if isinstance(e1, dict) else e1.id
        e1 = db.query(models.Expense).filter(models.Expense.id == e1_id).first()
        print(f"  新建 Expense id={e1.id}")

    # 安装费 1500（管理费用-其他）
    print("--- 安装费 1500（管理费用-其他）---")
    e2 = find_expense("其他", Decimal("1500"), "农民工安装费")
    if e2:
        print(f"  已存在 Expense id={e2.id}")
    else:
        e2 = dispatch(CreateExpense(
            account_id=2, operator="陈洪亮",
            expense=ExpenseCreate(
                category="其他",
                amount=Decimal("1500"),
                expense_date=datetime(2026, 6, 17),
                description="农民工安装费（微信转账，白条无发票，所得税汇算清缴需调增）",
                functional_category="管理费用",
                payment_method="private_advance",
            ),
        ), db)
        db.commit()
        e2_id = e2.get('id') if isinstance(e2, dict) else e2.id
        e2 = db.query(models.Expense).filter(models.Expense.id == e2_id).first()
        print(f"  新建 Expense id={e2.id}")

    # 销售佣金 3500（销售费用-其他）
    print("--- 销售佣金 3500（销售费用-其他）---")
    e3 = find_expense("其他", Decimal("3500"), "销售佣金")
    if e3:
        print(f"  已存在 Expense id={e3.id}")
    else:
        e3 = dispatch(CreateExpense(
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
        e3_id = e3.get('id') if isinstance(e3, dict) else e3.id
        e3 = db.query(models.Expense).filter(models.Expense.id == e3_id).first()
        print(f"  新建 Expense id={e3.id}")

    # ── 3. 验证凭证 ──
    print("\n=== 3. 验证凭证 ===")
    for eid, label in [(e1.id, "设备5387"), (e2.id, "安装费1500"), (e3.id, "佣金3500")]:
        moves = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_model == EntityType.EXPENSE,
            AccountMove.source_id == eid,
            AccountMove.is_reversal == False,
        ).all()
        print(f"\n--- {label} (Expense id={eid}) ---")
        for m in moves:
            print(f"  Move id={m.id}, name={m.name}")
            for line in m.line_ids:
                acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
                print(f"    {acct.code} {acct.name}: D={line.debit_l2} C={line.credit_l2}")

finally:
    db.close()

"""直接从总账生成 6 月 BS 和 IS 填报数据"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from finance_integration import get_or_create_ledger_id
from datetime import date

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)
    cutoff = date(2026, 6, 30)

    # 查所有叶子科目余额（截止 6-30）
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()

    balances = {}
    for a in accts:
        lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            AccountMoveLine.ledger_account_id == a.id,
            AccountMove.date_l1 <= cutoff,
            AccountMove.is_reversal == False,  # 注意：冲红凭证 is_reversal=True，但其借贷会抵消原凭证
        ).all()
        # 实际上应该包含所有凭证（含冲红），因为冲红是反向借贷
        lines_all = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            AccountMoveLine.ledger_account_id == a.id,
            AccountMove.date_l1 <= cutoff,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines_all)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines_all)
        bal = debit - credit
        if bal != 0:
            balances[a.code] = (a.name, bal)

    # 资产负债表
    print("=" * 70)
    print("资产负债表 (2026-06-30)")
    print("=" * 70)

    print("\n【流动资产】")
    assets = Decimal("0")
    for code, (name, bal) in sorted(balances.items()):
        if code.startswith("1") and not code.startswith("16") and not code.startswith("17"):
            print(f"  {code} {name}: {bal}")
            assets += bal

    print("\n【非流动资产】")
    non_current_assets = Decimal("0")
    for code, (name, bal) in sorted(balances.items()):
        if code.startswith("16") or code.startswith("17"):
            print(f"  {code} {name}: {bal}")
            non_current_assets += bal

    total_assets = assets + non_current_assets
    print(f"\n资产总计: {total_assets}")

    print("\n【流动负债】")
    liabilities = Decimal("0")
    for code, (name, bal) in sorted(balances.items()):
        if code.startswith("22") and bal < 0:
            print(f"  {code} {name}: {bal} (贷方)")
            liabilities += -bal
        elif code.startswith("22") and bal > 0:
            print(f"  {code} {name}: {bal} (借方, 留抵/预付)")

    print(f"\n负债合计: {liabilities}")

    print("\n【所有者权益】")
    equity = Decimal("0")
    for code, (name, bal) in sorted(balances.items()):
        if code.startswith("4"):
            print(f"  {code} {name}: {bal} (贷方)")
            equity += -bal

    print(f"\n权益合计: {equity}")
    print(f"\n负债+权益: {liabilities + equity}")
    print(f"平衡差额(资产-负债-权益): {total_assets - liabilities - equity}")

    # 利润表（6 月）
    print("\n" + "=" * 70)
    print("利润表 (2026-06)")
    print("=" * 70)

    period_start = date(2026, 6, 1)
    period_end = date(2026, 6, 30)

    # 损益类科目（6 月发生额）
    pnl_items = {}
    for a in accts:
        if a.code.startswith("6") or a.code.startswith("5"):
            lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
                AccountMoveLine.ledger_account_id == a.id,
                AccountMove.date_l1 >= period_start,
                AccountMove.date_l1 <= period_end,
            ).all()
            debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
            credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
            bal = credit - debit  # 收入类贷方-借方，费用类借方-贷方
            if a.code.startswith("6"):
                bal = debit - credit  # 费用类
            if bal != 0:
                pnl_items[a.code] = (a.name, bal)

    print("\n【营业收入】")
    revenue = Decimal("0")
    for code, (name, bal) in sorted(pnl_items.items()):
        if code.startswith("6001") or code.startswith("6051"):
            print(f"  {code} {name}: {bal}")
            revenue += bal
    print(f"  营业收入合计: {revenue}")

    print("\n【营业成本】")
    cogs = Decimal("0")
    for code, (name, bal) in sorted(pnl_items.items()):
        if code.startswith("6401"):
            print(f"  {code} {name}: {bal}")
            cogs += bal
    print(f"  营业成本合计: {cogs}")

    print("\n【税金及附加】")
    taxes = Decimal("0")
    for code, (name, bal) in sorted(pnl_items.items()):
        if code.startswith("6403"):
            print(f"  {code} {name}: {bal}")
            taxes += bal
    print(f"  税金及附加合计: {taxes}")

    print("\n【期间费用】")
    expenses = Decimal("0")
    for code, (name, bal) in sorted(pnl_items.items()):
        if code.startswith("6601") or code.startswith("6602") or code.startswith("6603"):
            print(f"  {code} {name}: {bal}")
            expenses += bal
    print(f"  期间费用合计: {expenses}")

    print("\n【其他】")
    other = Decimal("0")
    for code, (name, bal) in sorted(pnl_items.items()):
        if code.startswith("6711") or code.startswith("6301") or code.startswith("6101"):
            print(f"  {code} {name}: {bal}")
            other += bal

    print("\n【所得税费用】")
    income_tax = Decimal("0")
    for code, (name, bal) in sorted(pnl_items.items()):
        if code.startswith("6801"):
            print(f"  {code} {name}: {bal}")
            income_tax += bal

    gross_profit = revenue - cogs
    operating_profit = gross_profit - taxes - expenses
    total_profit = operating_profit + other
    net_profit = total_profit - income_tax

    print(f"\n营业利润: {operating_profit}")
    print(f"利润总额: {total_profit}")
    print(f"净利润: {net_profit}")

finally:
    db.close()

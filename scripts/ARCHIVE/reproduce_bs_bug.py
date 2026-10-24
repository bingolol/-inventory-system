"""复现前端 BS 导出的两个 bug"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from crud.finance.cwbb_xqykjzz import generate_cwbb_xqykjzz
from crud.finance.balance_sheet import generate_balance_sheet
from reports.definitions.balance_sheet import BALANCE_SHEET
from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from utils import end_of_day
from datetime import datetime
import models

db = SessionLocal()
try:
    account = db.query(models.Account).filter(models.Account.id == 2).first()
    print(f"账户: id={account.id}, name={account.name}")

    # ===== 复现 Bug 1: 其他应收款丢失 =====
    print("\n" + "=" * 70)
    print("Bug 1 复现: 其他应收款是否丢失")
    print("=" * 70)

    # 1.1 旧版函数 generate_balance_sheet
    bs_old = generate_balance_sheet(db, 2, "2026-06-30")
    print(f"\n[旧版 generate_balance_sheet]")
    print(f"  返回字段列表: {sorted(bs_old.keys())}")
    print(f"  other_receivable: {bs_old.get('other_receivable', '<字段不存在>')}")
    print(f"  1221 实际余额: 应该是 112.41")

    # 1.2 DSL 引擎
    cutoff = end_of_day(datetime(2026, 6, 30))
    sn = LedgerSnapshot(db, 2, bs_cutoff=cutoff)
    engine = ReportEngine()
    bs_dsl = engine.execute(BALANCE_SHEET, sn, source_mode="invoice")
    print(f"\n[DSL 报表引擎]")
    print(f"  other_receivable: {bs_dsl.get('other_receivable')}")

    # 1.3 前端导出函数 cwbb_xqykjzz
    cwbb = generate_cwbb_xqykjzz(db, 2, "quarterly", "2026-06-30", account)
    line8 = next(item for item in cwbb["balance_sheet"] if item["line_no"] == 8)
    print(f"\n[前端 cwbb_xqykjzz]")
    print(f"  line_no=8 ({line8['name']}): end_amount={line8['end_amount']}")
    print(f"  期望值: 112.41")

    if line8["end_amount"] == 0:
        print(f"  >>> BUG 1 已复现: 其他应收款显示 0.00，实际应为 112.41 <<<")
    else:
        print(f"  >>> BUG 1 未复现 <<<")

    # ===== 复现 Bug 2: 所有者权益双重计算 =====
    print("\n" + "=" * 70)
    print("Bug 2 复现: 所有者权益是否双重计算")
    print("=" * 70)

    # 2.1 旧版函数
    print(f"\n[旧版 generate_balance_sheet]")
    print(f"  paid_in_capital: {bs_old.get('paid_in_capital')}")
    print(f"  retained_earnings: {bs_old.get('retained_earnings')}")
    print(f"  period_profit: {bs_old.get('period_profit')}")
    print(f"  total_equity: {bs_old.get('total_equity')}")
    expected_equity = Decimal("9755.03")
    actual_equity = Decimal(str(bs_old.get('total_equity', 0)))
    if abs(actual_equity - expected_equity * 2) < Decimal("0.01"):
        print(f"  >>> BUG 2 已复现: total_equity={actual_equity} = 2 x {expected_equity}（双重计算） <<<")
    elif abs(actual_equity - expected_equity) < Decimal("0.01"):
        print(f"  >>> BUG 2 未复现: total_equity={actual_equity}（正确） <<<")
    else:
        print(f"  >>> BUG 2 状态未知: total_equity={actual_equity} <<<")

    # 2.2 DSL 引擎
    print(f"\n[DSL 报表引擎]")
    print(f"  retained_earnings: {bs_dsl.get('retained_earnings')}")
    print(f"  period_profit: {bs_dsl.get('period_profit')}")
    print(f"  total_equity: {bs_dsl.get('total_equity')}")

    # 2.3 前端导出函数
    line52 = next(item for item in cwbb["balance_sheet"] if item["line_no"] == 52)
    line30 = next(item for item in cwbb["balance_sheet"] if item["line_no"] == 30)
    line47 = next(item for item in cwbb["balance_sheet"] if item["line_no"] == 47)
    line53 = next(item for item in cwbb["balance_sheet"] if item["line_no"] == 53)
    print(f"\n[前端 cwbb_xqykjzz]")
    print(f"  line_no=30 资产合计: {line30['end_amount']}")
    print(f"  line_no=47 负债合计: {line47['end_amount']}")
    print(f"  line_no=52 所有者权益合计: {line52['end_amount']}")
    print(f"  line_no=53 负债+权益总计: {line53['end_amount']}")
    print(f"  期望: 资产=负债+权益, 权益=9755.03")
    diff = line30['end_amount'] - line53['end_amount']
    if abs(diff) > 0.01:
        print(f"  >>> BUG 2 已复现: 资产 {line30['end_amount']} != 负债+权益 {line53['end_amount']}，差额 {diff} <<<")
    else:
        print(f"  >>> BS 平衡 <<<")

finally:
    db.close()

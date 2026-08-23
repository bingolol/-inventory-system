"""用系统 BS 报表引擎查关键字段"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from finance_integration import get_or_create_ledger_id
from crud.finance._snapshot import LedgerSnapshot
from datetime import date, datetime

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)
    cutoff = datetime(2026, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, ledger_id, cutoff)

    print("=== BS 关键科目余额 ===")
    # 资产
    print(f"1002 银行存款: {sn.bal('1002')}")
    print(f"1221 其他应收款: {sn.bal('1221')}")
    print(f"1601 固定资产: {sn.bal('1601')}")
    print(f"1602 累计折旧: {sn.bal('1602')}")

    # 负债
    print(f"\n222101 销项税额 crd: {sn.crd('222101')}")
    print(f"222102 进项税额 bal: {sn.bal('222102')}")
    print(f"222103 小规模增值税 crd: {sn.crd('222103')}")
    print(f"222105 所得税 crd: {sn.crd('222105')}")
    print(f"222106 转出未交 bal: {sn.bal('222106')}")
    print(f"222107 未交增值税 crd: {sn.crd('222107')}")
    print(f"222110 城建税 crd: {sn.crd('222110')}")
    print(f"2241 其他应付款 crd: {sn.crd('2241')}")

    # 权益
    print(f"\n3001 实收资本 crd: {sn.crd('3001')}")
    print(f"4103 本年利润 crd: {sn.crd('4103')}")
    print(f"4104 利润分配 crd: {sn.crd('4104')}")

    # period_profit (P&L 净值，含 period_close)
    # 已月结后应为 0（P&L 被 period_close 抵消）
    pnl_total = Decimal("0")
    for code in ["6001", "6051", "6301", "6111", "6401", "6403",
                 "6601", "6602", "6603", "6801", "6701", "6711"]:
        bal = sn.bal(code)  # 前缀匹配
        if bal != 0:
            print(f"  P&L {code}: bal={bal}, c-d={-bal}")
            pnl_total += -bal
    print(f"\nP&L 净值(c-d, 含 period_close): {pnl_total}")

    # 计算
    print("\n=== 计算 ===")
    assets = sn.bal("1002") + sn.bal("1221") + sn.bal("1601") + sn.bal("1602")
    print(f"资产合计: {assets}")

    # 负债
    vat_net = (sn.crd("222101") + sn.crd("222103") + sn.crd("222107")) - (sn.bal("222102") + sn.bal("222106"))
    vat_payable_l1 = vat_net if vat_net > 0 else Decimal("0")
    surcharge = sn.crd("222110")
    income_tax = sn.crd("222105")
    other_payable = sn.crd("2241")
    liabilities = vat_payable_l1 + surcharge + income_tax + other_payable
    print(f"应交增值税: {vat_payable_l1}")
    print(f"附加税负债: {surcharge}")
    print(f"所得税负债: {income_tax}")
    print(f"其他应付款: {other_payable}")
    print(f"负债合计: {liabilities}")

    # 权益
    paid_in = sn.crd("3001")
    retained = sn.crd("4103") + sn.crd("4104")
    period_profit = pnl_total  # 已月结应为 0
    equity = paid_in + retained + period_profit
    print(f"实收资本: {paid_in}")
    print(f"留存收益(4103+4104): {retained}")
    print(f"当期净利润(period_profit): {period_profit}")
    print(f"权益合计: {equity}")

    print(f"\n负债+权益: {liabilities + equity}")
    print(f"平衡差额: {assets - liabilities - equity}")

finally:
    db.close()

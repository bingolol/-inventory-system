"""生成 6 月 BS/IS 最终填报数据 - 从系统报表引擎"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from finance_integration import get_or_create_ledger_id
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.balance_sheet import generate_balance_sheet
from crud.finance.income_statement import generate_income_statement
from datetime import datetime

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)
    cutoff = datetime(2026, 6, 30, 23, 59, 59)

    # BS
    print("=" * 70)
    print("资产负债表 (2026-06-30)")
    print("=" * 70)
    bs = generate_balance_sheet(db, ledger_id, "2026-06-30")
    bs_data = bs.get("balance_sheet", {})
    summary = bs.get("summary", {})

    print(f"\n【资产】")
    asset_fields = [
        ("ending_cash", "货币资金-库存现金"),
        ("ending_bank", "货币资金-银行存款"),
        ("accounts_receivable", "应收账款"),
        ("other_receivable", "其他应收款"),
        ("inventory", "存货"),
        ("fixed_assets_net", "固定资产净值"),
    ]
    total_assets_val = Decimal("0")
    for key, label in asset_fields:
        val = bs_data.get(key, {}).get("value", 0)
        if val:
            print(f"  {label}: {val}")
            total_assets_val += Decimal(str(val))

    print(f"\n  资产总计: {summary.get('total_assets', 0)}")

    print(f"\n【负债】")
    liability_fields = [
        ("accounts_payable", "应付账款"),
        ("other_payable", "其他应付款"),
        ("vat_payable_l1", "应交增值税"),
        ("surcharge_liability", "附加税"),
        ("income_tax_liability", "应交所得税"),
    ]
    for key, label in liability_fields:
        val = bs_data.get(key, {}).get("value", 0)
        if val:
            print(f"  {label}: {val}")

    print(f"\n  负债合计: {summary.get('total_liabilities', 0)}")

    print(f"\n【所有者权益】")
    equity_fields = [
        ("paid_in_capital", "实收资本"),
        ("retained_earnings", "留存收益"),
        ("period_profit", "当期净利润"),
    ]
    for key, label in equity_fields:
        val = bs_data.get(key, {}).get("value", 0)
        if val:
            print(f"  {label}: {val}")

    print(f"\n  权益合计: {summary.get('total_equity', 0)}")
    print(f"\n  负债+权益: {Decimal(str(summary.get('total_liabilities', 0))) + Decimal(str(summary.get('total_equity', 0)))}")

    # IS
    print("\n" + "=" * 70)
    print("利润表 (2026-06)")
    print("=" * 70)
    start = datetime(2026, 6, 1, 0, 0, 0)
    end = datetime(2026, 6, 30, 23, 59, 59)
    is_data = generate_income_statement(db, ledger_id, "2026-06-01", "2026-06-30")
    is_stmt = is_data.get("income_statement", {})
    is_summary = is_data.get("summary", {})

    is_fields = [
        ("revenue", "营业收入"),
        ("cost_of_goods_sold", "营业成本"),
        ("tax_surcharges", "税金及附加"),
        ("selling_expenses", "销售费用"),
        ("administrative_expenses", "管理费用"),
        ("financial_expenses", "财务费用"),
        ("operating_profit", "营业利润"),
        ("non_operating_income", "营业外收入"),
        ("non_operating_expense", "营业外支出"),
        ("income_tax_expense", "所得税费用"),
        ("net_profit", "净利润"),
    ]
    for key, label in is_fields:
        val = is_stmt.get(key, {}).get("value", 0)
        if val:
            print(f"  {label}: {val}")

    print(f"\n【概要】")
    for k, v in is_summary.items():
        print(f"  {k}: {v}")

finally:
    db.close()

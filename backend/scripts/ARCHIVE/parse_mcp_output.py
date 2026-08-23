"""直接用系统报表引擎生成 6 月 BS/IS - 用 DSL 引擎"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal
from finance_integration import get_or_create_ledger_id
from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from datetime import datetime

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)
    cutoff = datetime(2026, 6, 30, 23, 59, 59)

    # BS
    print("=" * 70)
    print("资产负债表 (2026-06-30)")
    print("=" * 70)
    engine = ReportEngine()
    bs_result = engine.generate("balance_sheet", db, ledger_id, {"date": cutoff})

    bs_data = bs_result.get("fields", {})
    print(f"\n【资产】")
    asset_items = [
        ("ending_cash", "货币资金-库存现金"),
        ("ending_bank", "货币资金-银行存款"),
        ("accounts_receivable", "应收账款"),
        ("other_receivable", "其他应收款"),
        ("inventory", "存货"),
        ("fixed_assets_net", "固定资产净值"),
        ("intangible_assets_net", "无形资产净值"),
    ]
    for key, label in asset_items:
        val = bs_data.get(key)
        if val and val != 0:
            print(f"  {label}: {val}")

    print(f"  资产总计: {bs_data.get('total_assets', 0)}")

    print(f"\n【负债】")
    liability_items = [
        ("accounts_payable", "应付账款"),
        ("other_payable", "其他应付款"),
        ("vat_payable_l1", "应交增值税"),
        ("surcharge_liability", "附加税"),
        ("income_tax_liability", "应交所得税"),
    ]
    for key, label in liability_items:
        val = bs_data.get(key)
        if val and val != 0:
            print(f"  {label}: {val}")

    print(f"  负债合计: {bs_data.get('total_liabilities', 0)}")

    print(f"\n【所有者权益】")
    equity_items = [
        ("paid_in_capital", "实收资本"),
        ("retained_earnings", "留存收益"),
        ("period_profit", "当期净利润"),
    ]
    for key, label in equity_items:
        val = bs_data.get(key)
        if val and val != 0:
            print(f"  {label}: {val}")

    print(f"  权益合计: {bs_data.get('total_equity', 0)}")
    total_lia = bs_data.get('total_liabilities', 0) or Decimal("0")
    total_eq = bs_data.get('total_equity', 0) or Decimal("0")
    total_a = bs_data.get('total_assets', 0) or Decimal("0")
    print(f"  负债+权益: {total_lia + total_eq}")
    print(f"  平衡差额: {total_a - total_lia - total_eq}")

    # IS
    print("\n" + "=" * 70)
    print("利润表 (2026-06)")
    print("=" * 70)
    start = datetime(2026, 6, 1, 0, 0, 0)
    is_result = engine.generate("income_statement", db, ledger_id,
                                 {"start_date": start, "end_date": cutoff})
    is_data = is_result.get("fields", {})

    is_items = [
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
    for key, label in is_items:
        val = is_data.get(key)
        if val and val != 0:
            print(f"  {label}: {val}")

finally:
    db.close()

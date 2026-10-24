"""生成巧游电子 Q2 正式财务报表"""
import os
import sys
from datetime import datetime
from decimal import Decimal

BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

import database
from database import SessionLocal
from crud.finance.balance_sheet import generate_balance_sheet
from crud.finance.income_statement import generate_income_statement

db = SessionLocal()
try:
    account_id = 2

    # ── Q2 利润表 ──
    print("╔" + "═" * 78 + "╗")
    print("║" + "巧游电子科技有限公司 2026年第二季度利润表".center(54) + "║")
    print("╚" + "═" * 78 + "╝")
    is_ = generate_income_statement(db, account_id, start_date="2026-04-01", end_date="2026-06-30")
    print(f"期间: {is_.get('period', '2026-04-01 至 2026-06-30')}\n")

    # 营业收入
    revenue = Decimal(str(is_.get("revenue", 0)))
    cogs = Decimal(str(is_.get("cost_of_goods_sold", 0)))
    gross_profit = Decimal(str(is_.get("gross_profit", 0)))
    selling_exp = Decimal(str(is_.get("selling_expenses", 0)))
    admin_exp = Decimal(str(is_.get("administrative_expenses", 0)))
    fin_exp = Decimal(str(is_.get("financial_expenses", 0)))
    tax_surcharges = Decimal(str(is_.get("tax_surcharges", 0)))
    urban_tax = Decimal(str(is_.get("urban_construction_tax_l1", 0)))
    edu_sur = Decimal(str(is_.get("education_surcharge_l1", 0)))
    local_edu = Decimal(str(is_.get("local_education_surcharge_l1", 0)))
    total_op_exp = Decimal(str(is_.get("total_operating_expenses", 0)))
    op_profit = Decimal(str(is_.get("operating_profit", 0)))
    non_op_income = Decimal(str(is_.get("non_operating_income", 0)))
    non_op_exp = Decimal(str(is_.get("non_operating_expense", 0)))
    gross_profit_total = Decimal(str(is_.get("gross_profit_total", 0)))
    income_tax = Decimal(str(is_.get("income_tax_expense", 0)))
    net_profit = Decimal(str(is_.get("net_profit", 0)))

    print(f"{'项目':<40}{'本期金额':>20}{'单位：元':>15}")
    print("─" * 75)
    print(f"{'一、营业收入':<40}{revenue:>20,.2f}{'':>15}")
    print(f"{'  减：营业成本':<40}{cogs:>20,.2f}{'':>15}")
    print(f"{'二、毛利润':<40}{gross_profit:>20,.2f}{'':>15}")
    print(f"{'  减：销售费用':<40}{selling_exp:>20,.2f}{'':>15}")
    print(f"{'      管理费用':<40}{admin_exp:>20,.2f}{'':>15}")
    print(f"{'      财务费用':<40}{fin_exp:>20,.2f}{'':>15}")
    print(f"{'      税金及附加':<40}{tax_surcharges:>20,.2f}{'':>15}")
    print(f"{'        其中：城建税':<40}{urban_tax:>20,.2f}{'':>15}")
    print(f"{'              教育费附加':<40}{edu_sur:>20,.2f}{'':>15}")
    print(f"{'              地方教育附加':<40}{local_edu:>20,.2f}{'':>15}")
    print(f"{'三、营业利润':<40}{op_profit:>20,.2f}{'':>15}")
    print(f"{'  加：营业外收入':<40}{non_op_income:>20,.2f}{'':>15}")
    print(f"{'  减：营业外支出':<40}{non_op_exp:>20,.2f}{'':>15}")
    print(f"{'四、利润总额':<40}{gross_profit_total:>20,.2f}{'':>15}")
    print(f"{'  减：所得税费用':<40}{income_tax:>20,.2f}{'':>15}")
    print(f"{'五、净利润':<40}{net_profit:>20,.2f}{'':>15}")
    print("─" * 75)

    # ── Q2 末资产负债表 ──
    print("\n")
    print("╔" + "═" * 78 + "╗")
    print("║" + "巧游电子科技有限公司 资产负债表（2026-06-30）".center(50) + "║")
    print("╚" + "═" * 78 + "╝")
    bs = generate_balance_sheet(db, account_id, date="2026-06-30")
    print(f"编制日期: 2026-06-30\n")

    # 资产
    monetary = Decimal(str(bs.get("monetary_funds", 0)))
    ar = Decimal(str(bs.get("accounts_receivable", 0)))
    other_rec = Decimal(str(bs.get("other_receivable", 0)))
    prepay = Decimal(str(bs.get("prepayments", 0)))
    inv = Decimal(str(bs.get("inventory", 0)))
    total_curr_assets = Decimal(str(bs.get("total_current_assets", 0)))
    fa_orig = Decimal(str(bs.get("fixed_assets_original", 0)))
    fa_dep = Decimal(str(bs.get("accumulated_depreciation", 0)))
    fa_net = Decimal(str(bs.get("fixed_assets_net", 0)))
    total_non_curr_assets = Decimal(str(bs.get("total_non_current_assets", 0)))
    total_assets = Decimal(str(bs.get("total_assets", 0)))

    # 负债
    ap = Decimal(str(bs.get("accounts_payable", 0)))
    other_pay = Decimal(str(bs.get("other_payable", 0)))
    tax_pay = Decimal(str(bs.get("tax_payable", 0)))
    vat_pay = Decimal(str(bs.get("vat_payable_l1", 0)))
    surcharge_liab = Decimal(str(bs.get("surcharge_liability", 0)))
    income_tax_liab = Decimal(str(bs.get("income_tax_liability", 0)))
    total_curr_liab = Decimal(str(bs.get("total_current_liabilities", 0)))
    total_non_curr_liab = Decimal(str(bs.get("total_non_current_liabilities", 0)))
    total_liab = Decimal(str(bs.get("total_liabilities", 0)))

    # 权益
    paid_in = Decimal(str(bs.get("paid_in_capital", 0)))
    retained = Decimal(str(bs.get("retained_earnings", 0)))
    total_equity = Decimal(str(bs.get("total_equity", 0)))
    total_le = Decimal(str(bs.get("total_liabilities_and_equity", 0)))

    balanced = bs.get("balanced", False)
    diff = Decimal(str(bs.get("diff", 0)))

    print(f"{'资产':<40}{'金额':>20}{'负债及所有者权益':<40}{'金额':>20}")
    print("─" * 120)
    print(f"{'流动资产：':<40}{'':>20}{'流动负债：':<40}{'':>20}")
    print(f"{'  货币资金':<40}{monetary:>20,.2f}{'  应付账款':<40}{ap:>20,.2f}")
    print(f"{'  应收账款':<40}{ar:>20,.2f}{'  其他应付款':<40}{other_pay:>20,.2f}")
    print(f"{'  其他应收款':<40}{other_rec:>20,.2f}{'  应交税费':<40}{tax_pay:>20,.2f}")
    print(f"{'  预付账款':<40}{prepay:>20,.2f}{'    其中：增值税':<40}{vat_pay:>20,.2f}")
    print(f"{'  存货':<40}{inv:>20,.2f}{'          附加税':<40}{surcharge_liab:>20,.2f}")
    print(f"{'':<40}{'':>20}{'          所得税':<40}{income_tax_liab:>20,.2f}")
    print(f"{'流动资产合计':<40}{total_curr_assets:>20,.2f}{'流动负债合计':<40}{total_curr_liab:>20,.2f}")
    print("─" * 120)
    print(f"{'非流动资产：':<40}{'':>20}{'非流动负债：':<40}{'':>20}")
    print(f"{'  固定资产原值':<40}{fa_orig:>20,.2f}{'  长期借款':<40}{Decimal('0'):>20,.2f}")
    print(f"{'  减：累计折旧':<40}{fa_dep:>20,.2f}{'':<40}{'':>20}")
    print(f"{'  固定资产净值':<40}{fa_net:>20,.2f}{'非流动负债合计':<40}{total_non_curr_liab:>20,.2f}")
    print(f"{'非流动资产合计':<40}{total_non_curr_assets:>20,.2f}{'':<40}{'':>20}")
    print("─" * 120)
    print(f"{'':<40}{'':>20}{'所有者权益：':<40}{'':>20}")
    print(f"{'':<40}{'':>20}{'  实收资本':<40}{paid_in:>20,.2f}")
    print(f"{'':<40}{'':>20}{'  留存收益':<40}{retained:>20,.2f}")
    print(f"{'':<40}{'':>20}{'所有者权益合计':<40}{total_equity:>20,.2f}")
    print("─" * 120)
    print(f"{'资产总计':<40}{total_assets:>20,.2f}{'负债和所有者权益总计':<40}{total_le:>20,.2f}")
    print("─" * 120)
    print(f"\n平衡状态: {'✓ 平衡' if balanced else '✗ 不平衡'}（差异: {diff:.2f}）")

    # ── 关键指标摘要 ──
    print("\n")
    print("╔" + "═" * 78 + "╗")
    print("║" + "关键财务指标摘要".center(64) + "║")
    print("╚" + "═" * 78 + "╝")
    print(f"{'指标':<30}{'数值':>20}{'说明':>30}")
    print("─" * 80)
    print(f"{'Q2营业收入':<30}{revenue:>20,.2f}{'4-1至6-30 含小规模+一般纳税人':>30}")
    print(f"{'Q2净利润':<30}{net_profit:>20,.2f}{'':>30}")
    print(f"{'Q2末资产总额':<30}{total_assets:>20,.2f}{'':>30}")
    print(f"{'Q2末负债总额':<30}{total_liab:>20,.2f}{'':>30}")
    print(f"{'Q2末净资产':<30}{total_equity:>20,.2f}{'':>30}")
    print(f"{'Q2末货币资金':<30}{monetary:>20,.2f}{'银行存款':>30}")
    print(f"{'Q2末其他应付款':<30}{other_pay:>20,.2f}{'陈洪亮垫付款':>30}")
    print(f"{'Q2末应交增值税':<30}{vat_pay:>20,.2f}{'':>30}")
    print(f"{'Q2末应交附加税':<30}{surcharge_liab:>20,.2f}{'城建税':>30}")
    print(f"{'Q2末应交所得税':<30}{income_tax_liab:>20,.2f}{'':>30}")

finally:
    db.close()

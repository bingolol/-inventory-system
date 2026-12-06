"""资产负债表 (会小企01表)"""

from datetime import datetime
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy import func as sqlfunc

import models
from utils import _d, Q2, end_of_day
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP
from models_finance import AccountMoveLine, Ledger
from lineage import reads

from .opening_balances import get_latest_opening_balance
from ._snapshot import LedgerSnapshot
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ACCUMULATED_AMORTIZATION, ACCUMULATED_DEPRECIATION, ADMINISTRATIVE_EXPENSES, ADVANCES_FROM_CUSTOMERS, ASSET_DISPOSAL_GAINS, BANK_DEPOSITS, CAPITAL_RESERVE, CASH_ON_HAND, CITY_CONSTRUCTION_TAX_PAYABLE, CONSUMPTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE, FINANCIAL_EXPENSES, FIXED_ASSETS, IIT_PAYABLE, INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE, INTANGIBLE_ASSETS, LAND_VALUE_ADDED_TAX_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE, LONG_TERM_LOANS, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, OTHER_PAYABLES, OTHER_RECEIVABLES, PAID_IN_CAPITAL, PAYROLL_PAYABLE, PENDING_PROPERTY_GAINS_LOSSES, PREPAYMENTS, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR, PROPERTY_TAX_PAYABLE, RESOURCE_TAX_PAYABLE, RETAINED_EARNINGS, SELLING_EXPENSES, SHORT_TERM_LOANS, STAMP_DUTY_PAYABLE, SURPLUS_RESERVE, TAXES_AND_SURCHARGES_EXPENSE, TAXES_PAYABLE, TAX_LATE_FEE_EXPENSE, URBAN_LAND_USE_TAX_PAYABLE, VAT_INPUT, VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID, VAT_UNPAID_TRANSFER, VEHICLE_AND_VESSEL_TAX_PAYABLE
from models import BankTransaction, OpeningBalance, Payment, Receipt, StockMove


@reads(OpeningBalance.cash_balance_l1)
@reads(OpeningBalance.bank_balance_l1)
@reads(OpeningBalance.retained_earnings_l1)
@reads(OpeningBalance.fixed_assets_original_l1)
@reads(OpeningBalance.accumulated_depreciation_l1)
@reads(OpeningBalance.intangible_assets_original_l1)
@reads(OpeningBalance.accumulated_amortization_l1)
@reads(OpeningBalance.accounts_payable_l1)
@reads(OpeningBalance.tax_payable_l1)
@reads(OpeningBalance.long_term_borrowings_l1)
@reads(OpeningBalance.paid_in_capital_l1)
@reads(Payment.amount_l1)
@reads(Receipt.amount_l1)
@reads(StockMove.quantity_l1)
@reads(StockMove.total_cost_l2)
@reads(AccountMoveLine.debit_l2)
@reads(AccountMoveLine.credit_l2)
@reads(BankTransaction.amount_l1)
def generate_balance_sheet(db: Session, account_id: int, date: str):
    """生成资产负债表"""
    query_date = datetime.strptime(date, "%Y-%m-%d")
    query_end = end_of_day(query_date)

    # ── 构造 snapshot：BS 只需要累计到截止日的数据 ──
    sn = LedgerSnapshot(db, account_id, bs_cutoff=query_end)

    opening_balance = sn.opening_balance

    if not opening_balance:
        opening_date = datetime(2000, 1, 1)
        opening_cash = Decimal('0')
        opening_bank = Decimal('0')
        opening_retained_earnings = Decimal('0')
        opening_fixed_assets_original = Decimal('0')
        opening_accumulated_depreciation = Decimal('0')
        opening_intangible_assets_original = Decimal('0')
        opening_accumulated_amortization = Decimal('0')
        opening_accounts_payable = Decimal('0')
        opening_tax_payable = Decimal('0')
        opening_long_term_borrowings = Decimal('0')
        opening_paid_in_capital = Decimal('0')
    else:
        opening_date = datetime.combine(opening_balance.date_l1, datetime.min.time())
        opening_cash = _d(opening_balance.cash_balance_l1)
        opening_bank = _d(opening_balance.bank_balance_l1)
        opening_retained_earnings = _d(opening_balance.retained_earnings_l1)
        opening_fixed_assets_original = _d(opening_balance.fixed_assets_original_l1)
        opening_accumulated_depreciation = _d(opening_balance.accumulated_depreciation_l1)
        opening_intangible_assets_original = _d(opening_balance.intangible_assets_original_l1)
        opening_accumulated_amortization = _d(opening_balance.accumulated_amortization_l1)
        opening_accounts_payable = _d(opening_balance.accounts_payable_l1)
        opening_tax_payable = _d(opening_balance.tax_payable_l1)
        opening_long_term_borrowings = _d(opening_balance.long_term_borrowings_l1)
        opening_paid_in_capital = _d(opening_balance.paid_in_capital_l1)

    # ── 流动资产 ──
    # 货币资金计算：单一真相源-从总账取数（通过 snapshot）
    cash_from_ledger = sn.bal(CASH_ON_HAND)
    bank_from_ledger = sn.bal(BANK_DEPOSITS)

    if sn.ledger and (cash_from_ledger != 0 or bank_from_ledger != 0):
        ending_cash = cash_from_ledger
        ending_bank = bank_from_ledger
    else:
        # 总账无数据时从 BankTransaction（L2 真相源）计算银行余额
        has_bank_accounts = db.query(models.BankAccount).filter(
            models.BankAccount.account_id == account_id
        ).first() is not None
        if has_bank_accounts:
            from sqlalchemy import case as sqlcase
            tx_net = db.query(
                sqlfunc.sum(
                    sqlcase(
                        (models.BankTransaction.transaction_type == 'inflow', models.BankTransaction.amount_l1),
                        else_=-models.BankTransaction.amount_l1
                    )
                )
            ).filter(
                models.BankTransaction.account_id == account_id
            ).scalar()
            bank_balance = opening_bank + _d(tx_net) if tx_net else opening_bank
            ending_cash = Decimal('0')
            ending_bank = bank_balance
        else:
            total_payments = _d(db.query(sqlfunc.sum(models.Payment.amount_l1)).filter(
                models.Payment.account_id == account_id,
                models.Payment.payment_method != "private_advance",
                models.Payment.payment_date_l1 >= opening_date,
                models.Payment.payment_date_l1 <= query_end,
            ).scalar())
            total_receipts = _d(db.query(sqlfunc.sum(models.Receipt.amount_l1)).filter(
                models.Receipt.account_id == account_id,
                models.Receipt.receipt_date_l1 >= opening_date,
                models.Receipt.receipt_date_l1 <= query_end,
            ).scalar())
            ending_cash = opening_cash - total_payments + total_receipts
            ending_bank = Decimal('0')

    # 应收账款 = 总账 1122
    accounts_receivable = sn.bal(ACCOUNTS_RECEIVABLE).quantize(Q2, rounding=ROUND_HALF_UP)
    opening_accounts_receivable = _d(opening_balance.accounts_receivable_l1) if opening_balance else Decimal('0')
    if accounts_receivable == 0 and opening_accounts_receivable > 0:
        accounts_receivable = opening_accounts_receivable

    # BR-7: 库存真相源是 StockMove 流水；唯一 accessor 在 reports.inventory
    from reports.inventory import stock_value
    inventory_value = stock_value(sn)[0]
    opening_inventory_value = _d(opening_balance.inventory_value_l1) if opening_balance else Decimal('0')
    if inventory_value == 0 and opening_inventory_value > 0:
        inventory_value = opening_inventory_value

    # 应付账款(2202)借方余额重分类到预付账款——与 DSL 同一口径（#397 要求两路径一致）
    ap_credit_raw = sn.crd(ACCOUNTS_PAYABLE).quantize(Q2, rounding=ROUND_HALF_UP)
    ap_debit_reclassified = max(-ap_credit_raw, Decimal('0'))

    prepayments = (sn.bal(PREPAYMENTS) + ap_debit_reclassified).quantize(Q2, rounding=ROUND_HALF_UP)

    # 其他应收款 = 总账 1221
    other_receivable = sn.bal(OTHER_RECEIVABLES).quantize(Q2, rounding=ROUND_HALF_UP)

    # ── 非流动资产 ──
    fixed_assets_original = sn.bal(FIXED_ASSETS).quantize(Q2, rounding=ROUND_HALF_UP)
    accumulated_depreciation = sn.crd(ACCUMULATED_DEPRECIATION).quantize(Q2, rounding=ROUND_HALF_UP)
    fixed_assets_net = fixed_assets_original - accumulated_depreciation

    intangible_assets_original = sn.bal(INTANGIBLE_ASSETS).quantize(Q2, rounding=ROUND_HALF_UP)
    accumulated_amortization = sn.crd(ACCUMULATED_AMORTIZATION).quantize(Q2, rounding=ROUND_HALF_UP)
    intangible_assets_net = intangible_assets_original - accumulated_amortization

    total_non_current_assets = fixed_assets_net + intangible_assets_net

    # ── 流动负债 ──
    # 负债科目借方余额按 #296 先例：负债行只列正常方向，借方部分落到同名具名隐藏
    # 字段并入流动资产合计（#397）。与 DSL 定义逐字段同名同口径。
    accounts_payable = max(ap_credit_raw, Decimal('0'))
    opening_accounts_payable = _d(opening_balance.accounts_payable_l1) if opening_balance else Decimal('0')
    if accounts_payable == 0 and opening_accounts_payable > 0:
        accounts_payable = opening_accounts_payable

    short_term_borrowings_raw = sn.crd(SHORT_TERM_LOANS).quantize(Q2, rounding=ROUND_HALF_UP)
    short_term_borrowings = max(short_term_borrowings_raw, Decimal('0'))
    short_term_loans_debit = max(-short_term_borrowings_raw, Decimal('0'))

    advance_receipts_raw = sn.crd(ADVANCES_FROM_CUSTOMERS).quantize(Q2, rounding=ROUND_HALF_UP)
    advance_receipts = max(advance_receipts_raw, Decimal('0'))
    advances_from_customers_debit = max(-advance_receipts_raw, Decimal('0'))

    salaries_payable_raw = sn.crd(PAYROLL_PAYABLE).quantize(Q2, rounding=ROUND_HALF_UP)
    salaries_payable = max(salaries_payable_raw, Decimal('0'))
    payroll_payable_debit = max(-salaries_payable_raw, Decimal('0'))

    other_payable_raw = sn.crd(OTHER_PAYABLES).quantize(Q2, rounding=ROUND_HALF_UP)
    other_payable = max(other_payable_raw, Decimal('0'))
    other_payables_debit = max(-other_payable_raw, Decimal('0'))

    # ── 应交税费 ──
    vat_credit = (sn.crd(VAT_OUTPUT) + sn.crd(VAT_UNPAID) + sn.crd(VAT_SMALL_SCALE)).quantize(Q2, rounding=ROUND_HALF_UP)
    vat_debit_balance = (sn.bal(VAT_INPUT) + sn.bal(VAT_UNPAID_TRANSFER)).quantize(Q2, rounding=ROUND_HALF_UP)
    vat_net = vat_credit - vat_debit_balance
    if vat_net > 0:
        vat_payable_l1 = vat_net
        prepaid_tax = Decimal("0")
    else:
        vat_payable_l1 = Decimal("0")
        prepaid_tax = (-vat_net).quantize(Q2, rounding=ROUND_HALF_UP)

    surcharge_liability_raw = (sn.crd(CITY_CONSTRUCTION_TAX_PAYABLE) + sn.crd(EDUCATION_SURCHARGE_PAYABLE)
                           + sn.crd(LOCAL_EDUCATION_SURCHARGE_PAYABLE) + sn.crd(CONSUMPTION_TAX_PAYABLE) + sn.crd(RESOURCE_TAX_PAYABLE)
                           + sn.crd(LAND_VALUE_ADDED_TAX_PAYABLE) + sn.crd(PROPERTY_TAX_PAYABLE) + sn.crd(URBAN_LAND_USE_TAX_PAYABLE)
                           + sn.crd(VEHICLE_AND_VESSEL_TAX_PAYABLE) + sn.crd(STAMP_DUTY_PAYABLE) + sn.crd(ENVIRONMENTAL_PROTECTION_TAX_PAYABLE)).quantize(Q2, rounding=ROUND_HALF_UP)
    surcharge_liability = max(surcharge_liability_raw, Decimal('0'))
    surcharge_debit = max(-surcharge_liability_raw, Decimal('0'))

    income_tax_liability_raw = sn.crd(INCOME_TAX_PAYABLE).quantize(Q2, rounding=ROUND_HALF_UP)
    income_tax_liability = max(income_tax_liability_raw, Decimal('0'))
    income_tax_overpaid = max(-income_tax_liability_raw, Decimal('0'))

    personal_income_tax_liability_raw = sn.crd(IIT_PAYABLE).quantize(Q2, rounding=ROUND_HALF_UP)
    personal_income_tax_liability = max(personal_income_tax_liability_raw, Decimal('0'))
    iit_payable_debit = max(-personal_income_tax_liability_raw, Decimal('0'))

    # 2221 应交税费父科目（account_codes 声明「不直接入账」，引擎不拦）：sn.crd 精确匹配，
    # 不会把 222101/222105/222108/222110… 子科目重复算进来。
    taxes_payable_debit = max(-sn.crd(TAXES_PAYABLE).quantize(Q2, rounding=ROUND_HALF_UP), Decimal('0'))

    tax_payable = (vat_payable_l1 + surcharge_liability + income_tax_liability + personal_income_tax_liability).quantize(Q2, rounding=ROUND_HALF_UP)

    # ── 非流动负债 ──
    long_term_borrowings_raw = sn.crd(LONG_TERM_LOANS).quantize(Q2, rounding=ROUND_HALF_UP)
    long_term_borrowings = max(long_term_borrowings_raw, Decimal('0'))
    long_term_loans_debit = max(-long_term_borrowings_raw, Decimal('0'))

    # ── 利润构成 ──
    # 复用 _profit.compute_cumulative_profit 统一损益计算（单一真相源），
    # 避免 BS 自行编写科目组合公式与 IS/engine_tax 漂移。
    # compute_cumulative_profit 返回利润总额（未减所得税），BS 需净利润故再减所得税。
    op_open = opening_date
    op_end = query_end
    from ._profit import compute_cumulative_profit
    profit_before_tax = compute_cumulative_profit(sn, op_open, op_end)
    it_d, it_c = sn.pnl_dc(INCOME_TAX_EXPENSE, op_open, op_end)
    income_tax_expense = (it_d - it_c).quantize(Q2, rounding=ROUND_HALF_UP)
    period_profit = (profit_before_tax - income_tax_expense).quantize(Q2, rounding=ROUND_HALF_UP)

    # ── 避免与 retained_earnings 双重计算 ──
    # 状态机设计（与 DSL 引擎 reports/definitions/balance_sheet.py 一致）：
    #   未月结 → 4103 余额=0，period_profit 是利润唯一来源
    #   已月结 → 4103 余额=本年累计利润，period_profit 必须置 0（利润已结转到 4103，不能再算一遍）
    # 否则 total_equity = retained_earnings(含4103) + period_profit(仍=利润) 会双重计算
    current_year_profit_check = sn.crd(PROFIT_FOR_YEAR).quantize(Q2, rounding=ROUND_HALF_UP)
    if current_year_profit_check != 0:
        period_profit = Decimal("0")

    # 附注展示字段（从 snapshot 取数，与 compute_cumulative_profit 同源）
    rev_d, rev_c = sn.pnl_dc(MAIN_BUSINESS_INCOME, op_open, op_end)
    other_rev_d, other_rev_c = sn.pnl_dc(OTHER_BUSINESS_INCOME, op_open, op_end)
    period_revenue = (rev_c - rev_d + other_rev_c - other_rev_d).quantize(Q2, rounding=ROUND_HALF_UP)
    cogs_d, cogs_c = sn.pnl_dc(MAIN_BUSINESS_COST, op_open, op_end)
    period_cogs = (cogs_d - cogs_c).quantize(Q2, rounding=ROUND_HALF_UP)
    _e1_d, _e1_c = sn.pnl_dc(ADMINISTRATIVE_EXPENSES, op_open, op_end)
    _e2_d, _e2_c = sn.pnl_dc(SELLING_EXPENSES, op_open, op_end)
    _e3_d, _e3_c = sn.pnl_dc(FINANCIAL_EXPENSES, op_open, op_end)
    period_expenses = ((_e1_d - _e1_c) + (_e2_d - _e2_c) + (_e3_d - _e3_c)).quantize(Q2, rounding=ROUND_HALF_UP)
    dep_d, dep_c = sn.pnl_dc(ACCUMULATED_DEPRECIATION, op_open, op_end)
    depreciation_expense = dep_c.quantize(Q2, rounding=ROUND_HALF_UP)
    amortization_expense = Decimal("0")
    noi_d, noi_c = sn.pnl_dc(NON_OPERATING_INCOME, op_open, op_end)
    ado_d, ado_c = sn.pnl_dc(ASSET_DISPOSAL_GAINS, op_open, op_end)
    non_operating_income = ((noi_c - noi_d) + (ado_c - ado_d)).quantize(Q2, rounding=ROUND_HALF_UP)
    noe_d, noe_c = sn.pnl_dc(NON_OPERATING_EXPENSES, op_open, op_end)
    adl_d, adl_c = sn.pnl_dc(TAX_LATE_FEE_EXPENSE, op_open, op_end)
    non_operating_expense = ((noe_d - noe_c) + (adl_d - adl_c)).quantize(Q2, rounding=ROUND_HALF_UP)
    # 6403 税金及附加：互斥回退（与 _profit.py compute_cumulative_profit 一致）
    # 主科目余额非0时直接用主科目，为0时才汇总子科目，避免主+子双重计算
    from ._profit import SURCHARGE_SUB_CODES
    sur_main_d, sur_main_c = sn.pnl_dc(TAXES_AND_SURCHARGES_EXPENSE, op_open, op_end)
    surcharge_expense = (sur_main_d - sur_main_c).quantize(Q2, rounding=ROUND_HALF_UP)
    if surcharge_expense == Decimal("0"):
        sur_sub_total = Decimal("0")
        for sc in SURCHARGE_SUB_CODES:
            sd, sc_v = sn.pnl_dc(sc, op_open, op_end)
            sur_sub_total += sd - sc_v
        surcharge_expense = sur_sub_total.quantize(Q2, rounding=ROUND_HALF_UP)

    # ── 所有者权益 ──
    # 与负债类同一形态（#397 拍板：权益类不登记例外）：权益行只列正常方向，借方余额
    # 落到同名具名隐藏字段并入流动资产合计。crud 此前没有 capital_reserve /
    # surplus_reserve 两行，双路径对拍要求同名键齐全，故一并补上。
    paid_in_capital_raw = sn.crd(PAID_IN_CAPITAL).quantize(Q2, rounding=ROUND_HALF_UP)
    paid_in_capital = max(paid_in_capital_raw, Decimal('0'))
    paid_in_capital_debit = max(-paid_in_capital_raw, Decimal('0'))

    capital_reserve_raw = sn.crd(CAPITAL_RESERVE).quantize(Q2, rounding=ROUND_HALF_UP)
    capital_reserve = max(capital_reserve_raw, Decimal('0'))
    capital_reserve_debit = max(-capital_reserve_raw, Decimal('0'))

    surplus_reserve_raw = sn.crd(SURPLUS_RESERVE).quantize(Q2, rounding=ROUND_HALF_UP)
    surplus_reserve = max(surplus_reserve_raw, Decimal('0'))
    surplus_reserve_debit = max(-surplus_reserve_raw, Decimal('0'))

    current_year_profit_raw = sn.crd(PROFIT_FOR_YEAR).quantize(Q2, rounding=ROUND_HALF_UP)
    current_year_profit = max(current_year_profit_raw, Decimal('0'))
    current_year_profit_debit = max(-current_year_profit_raw, Decimal('0'))

    # 4104 为年结转入的利润分配；3004 为以前年度损益调整结转的未分配利润（#71）
    retained_earnings_prev_raw = (sn.crd(PROFIT_DISTRIBUTION) + sn.crd(RETAINED_EARNINGS)).quantize(Q2, rounding=ROUND_HALF_UP)
    retained_earnings_prev = max(retained_earnings_prev_raw, Decimal('0'))
    retained_earnings_prev_debit = max(-retained_earnings_prev_raw, Decimal('0'))

    retained_earnings = (opening_retained_earnings
                         + current_year_profit
                         + retained_earnings_prev).quantize(Q2, rounding=ROUND_HALF_UP)
    total_equity = (paid_in_capital + capital_reserve + surplus_reserve
                    + retained_earnings + period_profit).quantize(Q2, rounding=ROUND_HALF_UP)

    # ── 汇总 ──
    total_current_assets = (ending_cash + ending_bank + accounts_receivable
                            + prepayments + inventory_value + prepaid_tax
                            + other_receivable
                            + income_tax_overpaid + taxes_payable_debit
                            + short_term_loans_debit + advances_from_customers_debit
                            + payroll_payable_debit + other_payables_debit
                            + surcharge_debit + iit_payable_debit
                            + long_term_loans_debit
                            + paid_in_capital_debit + capital_reserve_debit
                            + surplus_reserve_debit + current_year_profit_debit
                            + retained_earnings_prev_debit
                            + sn.bal(PENDING_PROPERTY_GAINS_LOSSES).quantize(Q2, rounding=ROUND_HALF_UP))
    total_assets = total_current_assets + total_non_current_assets
    total_non_current_liabilities = long_term_borrowings
    total_current_liabilities = (accounts_payable + salaries_payable + tax_payable
                                + other_payable + short_term_borrowings + advance_receipts)
    total_liabilities = total_current_liabilities + total_non_current_liabilities

    diff = total_assets - (total_liabilities + total_equity)
    balanced = abs(diff) <= MONEY_TOLERANCE

    return {
        "balanced": balanced,
        "diff": float(diff.quantize(Q2, rounding=ROUND_HALF_UP)),
        "date": date,
        # 资产
        "monetary_funds": (ending_cash + ending_bank).quantize(Q2, rounding=ROUND_HALF_UP),
        "accounts_receivable": accounts_receivable.quantize(Q2, rounding=ROUND_HALF_UP),
        "other_receivable": other_receivable.quantize(Q2, rounding=ROUND_HALF_UP),
        "prepayments": prepayments.quantize(Q2, rounding=ROUND_HALF_UP),
        "inventory": inventory_value.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_current_assets": total_current_assets.quantize(Q2, rounding=ROUND_HALF_UP),
        "fixed_assets_original": fixed_assets_original.quantize(Q2, rounding=ROUND_HALF_UP),
        "accumulated_depreciation": accumulated_depreciation.quantize(Q2, rounding=ROUND_HALF_UP),
        "fixed_assets_net": fixed_assets_net.quantize(Q2, rounding=ROUND_HALF_UP),
        "intangible_assets_original": intangible_assets_original.quantize(Q2, rounding=ROUND_HALF_UP),
        "accumulated_amortization": accumulated_amortization.quantize(Q2, rounding=ROUND_HALF_UP),
        "intangible_assets_net": intangible_assets_net.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_non_current_assets": total_non_current_assets.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_assets": total_assets.quantize(Q2, rounding=ROUND_HALF_UP),
        # 负债和所有者权益
        "accounts_payable": accounts_payable.quantize(Q2, rounding=ROUND_HALF_UP),
        "other_payable": other_payable.quantize(Q2, rounding=ROUND_HALF_UP),
        "short_term_borrowings": short_term_borrowings.quantize(Q2, rounding=ROUND_HALF_UP),
        "advance_receipts": advance_receipts.quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_payable": tax_payable.quantize(Q2, rounding=ROUND_HALF_UP),
        "vat_payable_l1": vat_payable_l1.quantize(Q2, rounding=ROUND_HALF_UP),
        "surcharge_liability": surcharge_liability.quantize(Q2, rounding=ROUND_HALF_UP),
        "income_tax_liability": income_tax_liability.quantize(Q2, rounding=ROUND_HALF_UP),
        "personal_income_tax_liability": personal_income_tax_liability.quantize(Q2, rounding=ROUND_HALF_UP),
        # 负债科目借方余额的具名去处（#296 先例，#397）；键名与 DSL 定义一致
        "_ap_debit_reclassified": ap_debit_reclassified.quantize(Q2, rounding=ROUND_HALF_UP),
        "_income_tax_overpaid": income_tax_overpaid.quantize(Q2, rounding=ROUND_HALF_UP),
        "_taxes_payable_debit": taxes_payable_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_short_term_loans_debit": short_term_loans_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_advances_from_customers_debit": advances_from_customers_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_payroll_payable_debit": payroll_payable_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_other_payables_debit": other_payables_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_surcharge_debit": surcharge_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_iit_payable_debit": iit_payable_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_long_term_loans_debit": long_term_loans_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_current_liabilities": total_current_liabilities.quantize(Q2, rounding=ROUND_HALF_UP),
        "salaries_payable": salaries_payable.quantize(Q2, rounding=ROUND_HALF_UP),
        "long_term_borrowings": long_term_borrowings.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_non_current_liabilities": total_non_current_liabilities.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_liabilities": total_liabilities.quantize(Q2, rounding=ROUND_HALF_UP),
        "paid_in_capital": paid_in_capital.quantize(Q2, rounding=ROUND_HALF_UP),
        "capital_reserve": capital_reserve.quantize(Q2, rounding=ROUND_HALF_UP),
        "surplus_reserve": surplus_reserve.quantize(Q2, rounding=ROUND_HALF_UP),
        "current_year_profit": current_year_profit.quantize(Q2, rounding=ROUND_HALF_UP),
        "retained_earnings_prev": retained_earnings_prev.quantize(Q2, rounding=ROUND_HALF_UP),
        # 权益科目借方余额的具名去处（#397 拍板：与负债类同一形态，不登记例外）
        "_paid_in_capital_debit": paid_in_capital_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_capital_reserve_debit": capital_reserve_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_surplus_reserve_debit": surplus_reserve_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_current_year_profit_debit": current_year_profit_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "_retained_earnings_prev_debit": retained_earnings_prev_debit.quantize(Q2, rounding=ROUND_HALF_UP),
        "retained_earnings": retained_earnings.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_equity": total_equity.quantize(Q2, rounding=ROUND_HALF_UP),
        "total_liabilities_and_equity": (total_liabilities + total_equity).quantize(Q2, rounding=ROUND_HALF_UP),
        # 利润构成（用于调试）
        "period_revenue": period_revenue.quantize(Q2, rounding=ROUND_HALF_UP),
        "period_cogs": period_cogs.quantize(Q2, rounding=ROUND_HALF_UP),
        "period_expenses": period_expenses.quantize(Q2, rounding=ROUND_HALF_UP),
        "depreciation_expense": depreciation_expense.quantize(Q2, rounding=ROUND_HALF_UP),
        "amortization_expense": amortization_expense.quantize(Q2, rounding=ROUND_HALF_UP),
        "non_operating_income": non_operating_income.quantize(Q2, rounding=ROUND_HALF_UP),
        "non_operating_expense": non_operating_expense.quantize(Q2, rounding=ROUND_HALF_UP),
        "period_profit": period_profit.quantize(Q2, rounding=ROUND_HALF_UP),
    }

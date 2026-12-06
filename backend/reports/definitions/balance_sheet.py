"""资产负债表定义 — 会小企01表"""
from reports.dsl import (
    Field, Part, Bucket, Check,
    LEDGER_BALANCE, LEDGER_CREDIT, LEDGER_PERIOD, LEDGER_COMPOSITE,
    SUM_FIELDS, DualSource, OPENING, ESCAPE_HATCH,
    INVOICE_TAX_NET,
    PositivePart, NegativePart, OpeningFallback, SubaccountFallback, Negate,
)
from reports.inventory import inventory_value
from utils.price import MONEY_TOLERANCE
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, APPENDIX_UNSEEDED_CODES, ACCUMULATED_AMORTIZATION, ACCUMULATED_DEPRECIATION, ADMINISTRATIVE_EXPENSES, ADVANCES_FROM_CUSTOMERS, ASSET_DISPOSAL_GAINS, BANK_DEPOSITS, CAPITAL_RESERVE, CASH_ON_HAND, CITY_CONSTRUCTION_TAX_PAYABLE, CONSUMPTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE, FINANCIAL_EXPENSES, FIXED_ASSETS, IIT_PAYABLE, INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE, INTANGIBLE_ASSETS, INVENTORY_GOODS, LAND_VALUE_ADDED_TAX_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE, LONG_TERM_LOANS, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, OTHER_PAYABLES, OTHER_RECEIVABLES, PAID_IN_CAPITAL, PAYROLL_PAYABLE, PENDING_PROPERTY_GAINS_LOSSES, PREPAYMENTS, PRODUCTION_COST, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR, PROPERTY_TAX_PAYABLE, RAW_MATERIALS, RESOURCE_TAX_PAYABLE, RETAINED_EARNINGS, SELLING_EXPENSES, SHORT_TERM_LOANS, STAMP_DUTY_PAYABLE, SURPLUS_RESERVE, TAXES_AND_SURCHARGES_EXPENSE, TAXES_PAYABLE, TAX_LATE_FEE_EXPENSE, URBAN_LAND_USE_TAX_PAYABLE, VAT_INPUT, VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID, VAT_UNPAID_TRANSFER, VEHICLE_AND_VESSEL_TAX_PAYABLE


# 应交税费合计行的字段键：本行由 Field 定义，键名以这里为准。
# 与 EntityType.TAX_PAYABLE（缴款实体的 related_entity_type 取值）分属两个命名空间（#202）。
TAX_PAYABLE_FIELD = "tax_payable"

# ── ESCAPE_HATCH: ending_cash 三级回退 ──
def _resolve_ending_cash(snapshot):
    from decimal import Decimal
    from utils import _d
    import models as m

    cash_bal, ids = snapshot.trace_bal(CASH_ON_HAND)
    if cash_bal != 0 or (snapshot.has_ledger and snapshot.trace_row_count):
        return cash_bal, ids

    db = snapshot.session
    aid = snapshot.account_id
    has_bank = db.query(m.BankAccount).filter(m.BankAccount.account_id == aid).first() is not None
    if has_bank:
        return Decimal("0"), []

    import models as models_mod
    from sqlalchemy import func as sqlfunc
    opening = snapshot.opening_balance
    ob_cash = _d(opening.cash_balance_l1) if opening else Decimal("0")
    total_payments = _d(db.query(sqlfunc.sum(models_mod.Payment.amount_l1)).filter(
        models_mod.Payment.account_id == aid,
        models_mod.Payment.payment_method != "private_advance",
        *snapshot.as_of_filters(models_mod.Payment.payment_date_l1),
    ).scalar())
    total_receipts = _d(db.query(sqlfunc.sum(models_mod.Receipt.amount_l1)).filter(
        models_mod.Receipt.account_id == aid,
        *snapshot.as_of_filters(models_mod.Receipt.receipt_date_l1),
    ).scalar())
    return ob_cash - total_payments + total_receipts, []


def _resolve_ending_bank(snapshot):
    from decimal import Decimal
    from utils import _d
    import models as m

    bank_bal, ids = snapshot.trace_bal(BANK_DEPOSITS)
    if bank_bal != 0 or (snapshot.has_ledger and snapshot.trace_row_count):
        return bank_bal, ids

    db = snapshot.session
    aid = snapshot.account_id
    has_bank = db.query(m.BankAccount).filter(m.BankAccount.account_id == aid).first()
    if has_bank:
        from sqlalchemy import func as sqlfunc, case as sqlcase
        opening = snapshot.opening_balance
        ob_bank = _d(opening.bank_balance_l1) if opening else Decimal("0")
        tx_net = db.query(
            sqlfunc.sum(
                sqlcase(
                    (m.BankTransaction.transaction_type == 'inflow', m.BankTransaction.amount_l1),
                    else_=-m.BankTransaction.amount_l1
                )
            )
        ).filter(m.BankTransaction.account_id == aid,
                 *snapshot.as_of_filters(m.BankTransaction.transaction_date_l1)).scalar()
        bank_balance = ob_bank + _d(tx_net) if tx_net else ob_bank
        return bank_balance, []

    return Decimal("0"), []


BALANCE_SHEET = [
    # ── 流动资产 ──
    Field("ending_cash", "库存现金",
        source=ESCAPE_HATCH(_resolve_ending_cash),
    visible=True),
    Field("ending_bank", "银行存款",
        source=ESCAPE_HATCH(_resolve_ending_bank),
    visible=True),

    Field("monetary_funds", "货币资金",
        source=SUM_FIELDS(["ending_cash", "ending_bank"]),
    visible=True),

    Field("accounts_receivable", "应收账款",
        source=LEDGER_BALANCE([ACCOUNTS_RECEIVABLE]),
        transform=OpeningFallback("accounts_receivable_l1"),
    visible=True),

    # ── 内部字段：应付账款(2202)借方余额重分类到预付账款 ──
    # 小企业会计准则要求供应商债权分类为预付账款（资产），
    # 而非应付账款借方余额（负债为负）。此处自动重分类。
    Field("_ap_debit_reclassified", "应付账款借方重分类",
        source=LEDGER_CREDIT([ACCOUNTS_PAYABLE]),
        transform=NegativePart(abs=True),
        visible=False,
    ),

    Field("_prepaid_1123", "预付账款科目余额",
        source=LEDGER_BALANCE([PREPAYMENTS]),
        visible=False,
    ),

    Field("prepayments", "预付账款",
        source=SUM_FIELDS(["_prepaid_1123", "_ap_debit_reclassified"]),
    visible=True),

    Field("inventory", "存货",
        source=ESCAPE_HATCH(inventory_value),
        transform=OpeningFallback("inventory_value_l1"),
    visible=True),
    # 存货其中项只展示分类，不重复加入资产合计。
    Field("raw_materials", "原材料", source=LEDGER_BALANCE([RAW_MATERIALS]), visible=True),
    Field("work_in_progress", "在产品", source=LEDGER_BALANCE([PRODUCTION_COST]), visible=True),
    Field("inventory_goods", "库存商品", source=LEDGER_BALANCE([INVENTORY_GOODS]), visible=True),
    Field("turnover_materials", "周转材料", source=LEDGER_BALANCE([APPENDIX_UNSEEDED_CODES["周转材料"]]), visible=True),

    Field("prepaid_tax", "预付税款",
        source=SUM_FIELDS(["_vat_net"]),
        transform=NegativePart(abs=True),
    visible=True),

    # 其他应收款（1221）：核算多缴所得税挂账等债权
    Field("other_receivable", "其他应收款",
        source=LEDGER_BALANCE([OTHER_RECEIVABLES]),
    visible=True),

    # 222105 借方余额重分类：负债侧不显示负数，金额并入流动资产合计；计提核实前
    # 性质（预缴/多缴/错记）待定，名称不按「多缴」断言（#296），核对走缴款差异视图
    Field("_income_tax_overpaid", "222105借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([INCOME_TAX_PAYABLE]),
        transform=NegativePart(abs=True),
        visible=False,
    ),

    Field("deferred_assets", "其他流动资产",
        source=LEDGER_BALANCE([PENDING_PROPERTY_GAINS_LOSSES]),
    visible=True),

    Field("total_current_assets", "流动资产合计",
        source=SUM_FIELDS(["monetary_funds", "accounts_receivable",
                           "prepayments", "inventory", "prepaid_tax",
                           "other_receivable", "_income_tax_overpaid",
                           "_taxes_payable_debit",
                           "_short_term_loans_debit", "_advances_from_customers_debit",
                           "_payroll_payable_debit", "_other_payables_debit",
                           "_surcharge_debit", "_iit_payable_debit",
                           "_long_term_loans_debit",
                           "_capital_reserve_debit", "_surplus_reserve_debit",
                           "_paid_in_capital_debit", "_current_year_profit_debit",
                           "_retained_earnings_prev_debit",
                           "deferred_assets"]),
    visible=True),

    # ── 非流动资产 ──
    Field("fixed_assets_original", "固定资产原值",
        source=LEDGER_BALANCE([FIXED_ASSETS]),
    visible=True),
    Field("accumulated_depreciation", "累计折旧",
        source=LEDGER_CREDIT([ACCUMULATED_DEPRECIATION]),
        transform=Negate(),
    visible=True),
    Field("fixed_assets_net", "固定资产净值",
        source=SUM_FIELDS(["fixed_assets_original", "accumulated_depreciation"]),
    visible=True),

    Field("intangible_assets_original", "无形资产原值",
        source=LEDGER_BALANCE([INTANGIBLE_ASSETS]),
    visible=True),
    Field("accumulated_amortization", "累计摊销",
        source=LEDGER_CREDIT([ACCUMULATED_AMORTIZATION]),
        transform=Negate(),
    visible=True),
    Field("intangible_assets_net", "无形资产净值",
        source=SUM_FIELDS(["intangible_assets_original", "accumulated_amortization"]),
    visible=True),

    Field("total_non_current_assets", "非流动资产合计",
        source=SUM_FIELDS(["fixed_assets_net", "intangible_assets_net"]),
    visible=True),

    Field("total_assets", "资产总计",
        source=SUM_FIELDS(["total_current_assets", "total_non_current_assets"]),
    visible=True),

    # ── 流动负债 ──
    # 负债科目出现借方余额属异常（负债不该为负），按 #296 先例处理：负债行只列正常
    # 方向（PositivePart），借方部分不隐藏、不折 0 冒充，落到同名具名隐藏字段并入
    # 流动资产合计，字段名标「性质待核」。全量扫科目表的判据在
    # tests/invariants/test_liability_debit_destination.py。
    Field("short_term_borrowings", "短期借款",
        source=LEDGER_CREDIT([SHORT_TERM_LOANS]),
        transform=PositivePart(),
    visible=True),
    Field("_short_term_loans_debit", "2001借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([SHORT_TERM_LOANS]),
        transform=NegativePart(abs=True),
    visible=False),

    Field("advance_receipts", "预收账款",
        source=LEDGER_CREDIT([ADVANCES_FROM_CUSTOMERS]),
        transform=PositivePart(),
    visible=True),
    Field("_advances_from_customers_debit", "2203借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([ADVANCES_FROM_CUSTOMERS]),
        transform=NegativePart(abs=True),
    visible=False),

    # 内部字段：2202 贷方余额（正常应付），借方余额已重分类到 prepayments
    Field("_ap_credit_part", "应付账款贷方部分",
        source=LEDGER_CREDIT([ACCOUNTS_PAYABLE]),
        transform=PositivePart(),
        visible=False,
    ),

    Field("accounts_payable", "应付账款",
        source=SUM_FIELDS(["_ap_credit_part"]),
        transform=OpeningFallback("accounts_payable_l1"),
    visible=True),

    Field("salaries_payable", "应付职工薪酬",
        source=LEDGER_CREDIT([PAYROLL_PAYABLE]),
        transform=PositivePart(),
    visible=True),
    Field("_payroll_payable_debit", "2211借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([PAYROLL_PAYABLE]),
        transform=NegativePart(abs=True),
    visible=False),

    Field("other_payable", "其他应付款",
        source=LEDGER_CREDIT([OTHER_PAYABLES]),
        transform=PositivePart(),
    visible=True),
    Field("_other_payables_debit", "2241借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([OTHER_PAYABLES]),
        transform=NegativePart(abs=True),
    visible=False),

    # ── 应交税费 ──
    # 应交增值税以总账为真相源：销项/进项/转出/未交等科目净额。
    # 发票口径仅用于 reconciliation 对账，不作为报表主取值。
    # 无票销售的销项税同样由凭证写入 222103/222101，总账与申报口径一致；
    # 仍保留总账为主取值以保持报表层与凭证层的一致性。
    # 使用 side=None 取净额(d-c)再 *sign，确保退货红冲（对边分录）正确抵消。
    Field("_vat_net", None,
        source=LEDGER_COMPOSITE(parts=[
            # 销项税等：净贷方余额 = c-d = -(d-c)
            Part(codes=[VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID], side=None, sign=-1),
            # 进项税等：净借方余额取负 = -(d-c)
            Part(codes=[VAT_INPUT, VAT_UNPAID_TRANSFER], side=None, sign=-1),
        ]),
    visible=True),
    Field("vat_payable_l1", "应交增值税",
        source=SUM_FIELDS(["_vat_net"]),
        transform=PositivePart(),
    visible=True),

    Field("surcharge_liability", "附加税负债",
        source=LEDGER_CREDIT([CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE,
                              CONSUMPTION_TAX_PAYABLE, RESOURCE_TAX_PAYABLE, LAND_VALUE_ADDED_TAX_PAYABLE, PROPERTY_TAX_PAYABLE,
                              URBAN_LAND_USE_TAX_PAYABLE, VEHICLE_AND_VESSEL_TAX_PAYABLE, STAMP_DUTY_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE]),
        transform=PositivePart(),
    visible=True),
    Field("_surcharge_debit", "附加税借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE,
                              CONSUMPTION_TAX_PAYABLE, RESOURCE_TAX_PAYABLE, LAND_VALUE_ADDED_TAX_PAYABLE, PROPERTY_TAX_PAYABLE,
                              URBAN_LAND_USE_TAX_PAYABLE, VEHICLE_AND_VESSEL_TAX_PAYABLE, STAMP_DUTY_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE]),
        transform=NegativePart(abs=True),
    visible=False),

    Field("income_tax_liability", "应交所得税",
        source=LEDGER_CREDIT([INCOME_TAX_PAYABLE]),
        transform=PositivePart(),    # 借方余额不显示为负债，已并入 _income_tax_overpaid（性质待核）
    visible=True),
    Field("personal_income_tax_liability", "应交个人所得税",
        source=LEDGER_CREDIT([IIT_PAYABLE]),
        transform=PositivePart(),
    visible=True),
    Field("_iit_payable_debit", "222108借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([IIT_PAYABLE]),
        transform=NegativePart(abs=True),
    visible=False),

    # 2221 应交税费父科目：account_codes 声明「不直接入账」，但引擎不拦；一旦被过账
    # 余额会从两条报表路径同时消失。精确匹配（prefix_match=False），否则会与
    # 222101/222103/222105/222108/222110… 子科目行重复计算同一笔分录。
    Field("_taxes_payable_debit", "2221借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([TAXES_PAYABLE], prefix_match=False),
        transform=NegativePart(abs=True),
    visible=False),

    Field(TAX_PAYABLE_FIELD, "应交税费合计",
        source=SUM_FIELDS(["vat_payable_l1", "surcharge_liability",
                           "income_tax_liability", "personal_income_tax_liability"]),
    visible=True),

    Field("total_current_liabilities", "流动负债合计",
        source=SUM_FIELDS(["accounts_payable", "salaries_payable",
                           TAX_PAYABLE_FIELD, "other_payable", "short_term_borrowings", "advance_receipts"]),
    visible=True),

    # ── 非流动负债 ──
    Field("long_term_borrowings", "长期借款",
        source=LEDGER_CREDIT([LONG_TERM_LOANS]),
        transform=PositivePart(),
    visible=True),
    Field("_long_term_loans_debit", "2501借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([LONG_TERM_LOANS]),
        transform=NegativePart(abs=True),
    visible=False),

    Field("total_non_current_liabilities", "非流动负债合计",
        source=SUM_FIELDS(["long_term_borrowings"]),
    visible=True),

    Field("total_liabilities", "负债合计",
        source=SUM_FIELDS(["total_current_liabilities", "total_non_current_liabilities"]),
    visible=True),

    # ── 所有者权益 ──
    # 权益科目借方余额与负债类同一形态（#397 拍板：不登记例外）：权益行只列正常方向
    # （PositivePart），借方部分落到具名隐藏字段并入流动资产合计，字段名标「性质待核」。
    Field("capital_reserve", "资本公积",
        source=LEDGER_CREDIT([CAPITAL_RESERVE]),
        transform=PositivePart(),
    visible=True),
    Field("_capital_reserve_debit", "3002借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([CAPITAL_RESERVE]),
        transform=NegativePart(abs=True),
    visible=False),

    Field("surplus_reserve", "盈余公积",
        source=LEDGER_CREDIT([SURPLUS_RESERVE]),
        transform=PositivePart(),
    visible=True),
    Field("_surplus_reserve_debit", "3101借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([SURPLUS_RESERVE]),
        transform=NegativePart(abs=True),
    visible=False),

    Field("paid_in_capital", "实收资本",
        source=LEDGER_CREDIT([PAID_IN_CAPITAL]),
        transform=PositivePart(),
    visible=True),
    Field("_paid_in_capital_debit", "3001借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([PAID_IN_CAPITAL]),
        transform=NegativePart(abs=True),
    visible=False),

    Field("current_year_profit", "本年利润",
        source=LEDGER_CREDIT([PROFIT_FOR_YEAR]),
        transform=PositivePart(),
    visible=True),
    Field("_current_year_profit_debit", "4103借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([PROFIT_FOR_YEAR]),
        transform=NegativePart(abs=True),
    visible=False),

    Field("retained_earnings_prev", "利润分配",
        source=LEDGER_CREDIT([PROFIT_DISTRIBUTION, RETAINED_EARNINGS]),
        transform=PositivePart(),
    visible=True),
    Field("_retained_earnings_prev_debit", "4104/3004借方余额（性质待核，已并入流动资产合计）",
        source=LEDGER_CREDIT([PROFIT_DISTRIBUTION, RETAINED_EARNINGS]),
        transform=NegativePart(abs=True),
    visible=False),

    # 当期净利润（状态机设计，避免与 retained_earnings 双重计算）
    #
    # 状态机原理：
    #   未月结 → P&L 累计净值 = 利润（period_profit 是利润唯一来源，retained_earnings 中 crd(4103)=0）
    #   已月结 → P&L 累计净值被 period_close 抵消 = 0（period_profit=0，利润切换到 retained_earnings 的 crd(4103)）
    #   已年结 → 同上，利润在 retained_earnings 的 crd(4104)
    #
    # 关键：bucket 必须是 ALL（含 period_close），不能是 PNL_EXCLUDED。
    # 若改为 PNL_EXCLUDED，period_profit 会读 P&L 业务分录净值（永远=利润，因业务分录不因月结被物理删除），
    # 与 retained_earnings 的 crd(4103)/crd(4104) 双重计算，total_equity 多算一遍利润。
    #
    # prefix_match=True：P&L 明细写在子科目（如 640302 城建税），精确查主科目 6403 会漏掉子科目。
    # 前缀匹配 6403% 覆盖 640302/640303/640304，会计科目编码体系（4-2-2 结构）保证不会误伤。
    #
    # side=None 取净额(d-c)，sign=-1 转为 c-d：
    #   收入类 c > d → (c-d) 正值；费用类 d > c → (c-d) 负值
    Field("period_profit", "当期净利润",
        source=LEDGER_COMPOSITE(
            parts=[
                Part(codes=[MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME, NON_OPERATING_INCOME, ASSET_DISPOSAL_GAINS, MAIN_BUSINESS_COST, TAXES_AND_SURCHARGES_EXPENSE,
                            ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, FINANCIAL_EXPENSES, INCOME_TAX_EXPENSE, NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE],
                     side=None, sign=-1, prefix_match=True),
            ],
            bucket=Bucket.ALL,
        ),
    visible=True),

    # 留存收益 = 期初留存 + 本年利润 + 利润分配
    Field("_opening_retained", None,
        source=OPENING("retained_earnings"),
    visible=True),
    Field("retained_earnings", "留存收益",
        source=SUM_FIELDS(["_opening_retained", "current_year_profit",
                           "retained_earnings_prev"]),
    visible=True),

    Field("total_equity", "所有者权益合计",
        source=SUM_FIELDS(["paid_in_capital", "retained_earnings",
                           "period_profit", "capital_reserve", "surplus_reserve"]),
    visible=True),

    Field("total_liabilities_and_equity", "负债和所有者权益总计",
        source=SUM_FIELDS(["total_liabilities", "total_equity"]),
    visible=True),
]

BALANCE_CHECKS = [
    Check(left=["total_assets"], op="==",
          right=["total_liabilities", "total_equity"],
          desc="资产 = 负债 + 权益", tolerance=MONEY_TOLERANCE),
]

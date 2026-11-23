"""利润表定义 — 会小企02表

设计原则（方案 C）：
- 汇总字段（gross_profit / total_operating_expenses / operating_profit /
  gross_profit_total / net_profit）禁止用 LEDGER_COMPOSITE 重新写公式，
  必须用 SUM_FIELDS 引用已定义的子字段。
- 子字段（revenue / cogs / expenses / tax_surcharges）各自挂 transform，
  汇总字段自动继承子字段的计算结果（含 SubaccountFallback）。
- 这样消灭了"同一逻辑两处定义漂移"的 bug（如 gross_profit_total 漏 6403 子科目）。
"""
from reports.dsl import (
    Field, Part, Bucket,
    LEDGER_COMPOSITE, LEDGER_PERIOD, SUM_FIELDS, ESCAPE_HATCH,
    SubaccountFallback, ExpenseCategory, BankFinancial,
)
from crud.finance._profit import SURCHARGE_SUB_CODES
from account_codes import ACCUMULATED_DEPRECIATION, ADMINISTRATIVE_EXPENSES, ASSET_DISPOSAL_GAINS, FINANCIAL_EXPENSES, INCOME_TAX_EXPENSE, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, SELLING_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE, TAX_LATE_FEE_EXPENSE, TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_CONSUMPTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_LAND_VALUE_ADDED, TAX_SURCHARGE_LOCAL_EDUCATION, TAX_SURCHARGE_PROPERTY, TAX_SURCHARGE_RESOURCE, TAX_SURCHARGE_STAMP_DUTY, TAX_SURCHARGE_URBAN_LAND_USE, TAX_SURCHARGE_VEHICLE_AND_VESSEL


def _resolve_cumulative_profit(snapshot):
    """利润总额：与月结所得税基数保持一致"""
    from crud.finance._profit import compute_cumulative_profit
    start = snapshot.window_start
    end = snapshot.window_end
    return compute_cumulative_profit(snapshot, start, end), []


INCOME_STATEMENT = [
    # ── 叶子字段：直接从总账取数 ──
    Field("revenue", "营业收入",
        source=LEDGER_COMPOSITE(parts=[
            Part(codes=[MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME], side="credit", sign=+1),
            Part(codes=[MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME], side="debit", sign=-1),
        ], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    Field("cost_of_goods_sold", "营业成本",
        source=LEDGER_PERIOD([MAIN_BUSINESS_COST], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    Field("selling_expenses", "销售费用",
        source=LEDGER_PERIOD([SELLING_EXPENSES], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    Field("administrative_expenses", "管理费用",
        source=LEDGER_PERIOD([ADMINISTRATIVE_EXPENSES], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    # ── 销售费用 / 管理费用的法定其中项（会小企02表 11~16 行）──
    # 这五行都记在 6601/6602 下，靠费用单上用户明确选的类别区分，不靠科目编码。
    # 类别同义词在这里列全（如「广告费」与「广告费和业务宣传费」），
    # 与 legacy `_confirmed_expense_details` 的 categories 表同一份口径。
    Field("goods_repair", "商品维修费",
        source=ExpenseCategory([SELLING_EXPENSES], ['商品维修费']),
    visible=True),
    Field("advertising", "广告费和业务宣传费",
        source=ExpenseCategory([SELLING_EXPENSES], ['广告费', '业务宣传费', '广告费和业务宣传费']),
    visible=True),
    Field("startup", "开办费",
        source=ExpenseCategory([ADMINISTRATIVE_EXPENSES], ['开办费']),
    visible=True),
    Field("entertainment", "业务招待费",
        source=ExpenseCategory([ADMINISTRATIVE_EXPENSES], ['业务招待费']),
    visible=True),
    Field("research", "研究费用",
        source=ExpenseCategory([ADMINISTRATIVE_EXPENSES], ['研究费用', '研发费']),
    visible=True),

    Field("financial_expenses", "财务费用",
        source=LEDGER_PERIOD([FINANCIAL_EXPENSES], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    # 会小企02表第19行「其中：利息费用（收入以"-"号填列）」。
    # 只认已由银行流水确认的利息；未分类的财务费用是待确认缺口，
    # 由底稿按 legacy 的 financial_unclassified 标 pending，不混进本行金额。
    Field("interest_net_expense", "利息费用",
        source=BankFinancial([FINANCIAL_EXPENSES]),
    visible=True),

    # 6403 主科目余额为 0 时回退到子科目（与 _profit.py SURCHARGE_SUB_CODES 同源，11 个子科目）
    Field("tax_surcharges", "税金及附加",
        source=LEDGER_PERIOD([TAXES_AND_SURCHARGES_EXPENSE], bucket=Bucket.PNL_EXCLUDED),
        transform=SubaccountFallback(SURCHARGE_SUB_CODES),
    visible=True),

    # ── 附加税明细 ──
    Field("consumption_tax", "消费税",
        source=LEDGER_PERIOD([TAX_SURCHARGE_CONSUMPTION], bucket=Bucket.PNL_EXCLUDED),
    visible=True),
    Field("urban_construction_tax_l1", "城建税",
        source=LEDGER_PERIOD([TAX_SURCHARGE_CITY_CONSTRUCTION], bucket=Bucket.PNL_EXCLUDED),
    visible=True),
    Field("education_surcharge_l1", "教育费附加",
        source=LEDGER_PERIOD([TAX_SURCHARGE_EDUCATION], bucket=Bucket.PNL_EXCLUDED),
    visible=True),
    Field("local_education_surcharge_l1", "地方教育附加",
        source=LEDGER_PERIOD([TAX_SURCHARGE_LOCAL_EDUCATION], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    # ── 税金及附加的其余法定明细（会小企02表 6/7/8/9 行）──
    # 每一项都是 6403 下的一个专用子科目，按科目精确取数即可，与 legacy
    # generate_income_statement 的 surcharge_detail_codes 同一份口径。
    # 第 8 行「城镇土地使用税、房产税、车船税、印花税」是四税合一，
    # 四个字段分开声明、由行次映射表求和，避免在取数层提前合并而丢掉单项。
    Field("resource_tax", "资源税",
        source=LEDGER_PERIOD([TAX_SURCHARGE_RESOURCE], bucket=Bucket.PNL_EXCLUDED),
    visible=True),
    Field("land_appreciation_tax", "土地增值税",
        source=LEDGER_PERIOD([TAX_SURCHARGE_LAND_VALUE_ADDED], bucket=Bucket.PNL_EXCLUDED),
    visible=True),
    Field("property_tax", "房产税",
        source=LEDGER_PERIOD([TAX_SURCHARGE_PROPERTY], bucket=Bucket.PNL_EXCLUDED),
    visible=True),
    Field("land_use_tax", "城镇土地使用税",
        source=LEDGER_PERIOD([TAX_SURCHARGE_URBAN_LAND_USE], bucket=Bucket.PNL_EXCLUDED),
    visible=True),
    Field("vehicle_vessel_tax", "车船税",
        source=LEDGER_PERIOD([TAX_SURCHARGE_VEHICLE_AND_VESSEL], bucket=Bucket.PNL_EXCLUDED),
    visible=True),
    Field("stamp_tax", "印花税",
        source=LEDGER_PERIOD([TAX_SURCHARGE_STAMP_DUTY], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    Field("depreciation_expense", "折旧费用",
        source=LEDGER_PERIOD([ACCUMULATED_DEPRECIATION], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    Field("non_operating_income", "营业外收入",
        source=LEDGER_COMPOSITE(parts=[
            Part(codes=[NON_OPERATING_INCOME, ASSET_DISPOSAL_GAINS], side="credit", sign=+1),
            Part(codes=[NON_OPERATING_INCOME, ASSET_DISPOSAL_GAINS], side="debit", sign=-1),
        ], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    Field("non_operating_expense", "营业外支出",
        source=LEDGER_COMPOSITE(parts=[
            Part(codes=[NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE], side="debit", sign=+1),
            Part(codes=[NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE], side="credit", sign=-1),
        ], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    # 会小企02表第29行“其中：税收滞纳金”，只作其中项，不加入利润总额。
    # 6711 是系统内部明细编码；报表生成器还会按来源分类决定是否待确认。
    Field("tax_late_fee", "税收滞纳金",
        source=LEDGER_PERIOD([TAX_LATE_FEE_EXPENSE], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    Field("income_tax_expense", "所得税费用",
        source=LEDGER_PERIOD([INCOME_TAX_EXPENSE], bucket=Bucket.PNL_EXCLUDED),
    visible=True),

    # ── 汇总字段：只引用子字段，禁止重新写科目公式 ──
    # 费用/成本用 sign=-1，收入用 sign=+1
    Field("gross_profit", "营业毛利",
        source=SUM_FIELDS([
            ("revenue", +1),
            ("cost_of_goods_sold", -1),
        ]),
    visible=True),

    Field("total_operating_expenses", "营业费用合计",
        source=SUM_FIELDS([
            ("selling_expenses", +1),
            ("administrative_expenses", +1),
            ("financial_expenses", +1),
            ("tax_surcharges", +1),
        ]),
    visible=True),

    Field("operating_profit", "营业利润",
        source=SUM_FIELDS([
            ("gross_profit", +1),
            ("total_operating_expenses", -1),
        ]),
    visible=True),

    # 利润总额 = 统一税基口径
    Field("gross_profit_total", "利润总额",
        source=ESCAPE_HATCH(_resolve_cumulative_profit),
    visible=True),

    Field("net_profit", "净利润",
        source=SUM_FIELDS([
            ("gross_profit_total", +1),
            ("income_tax_expense", -1),
        ]),
    visible=True),
]

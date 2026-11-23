"""会小企01/02/03表行次映射表 — 报送底稿行的唯一真相源

每行声明两件事，消费方各取所需：
- 底稿拼装（crud/finance/cwbb_xqykjzz.py）：行次、行名、取数键、官方表样展示口径；
- 第三条对账 side（reports/reconcile.py 的 reconcile_cwbb_draft）：底稿行对应
  哪些 DSL 字段、哪些展示变换要在比对前归一、哪些行没有 DSL 对应（登记为跳过）。

设计约束：
- 行次 ↔ DSL 字段的对应只活在这一张表里，拼装循环与比对器都从这里读，
  两处各抄一份就会漂移（#265 票面缺陷）。
- display_abs / display_negate 是官方表样的展示口径（正数列示），不是真值派生：
  比对侧把它们当成声明的展示变换归一后比对；底稿数值本身不变。
  累计折旧的 abs 会掩盖异常借方余额的方向分叉——这个风险登记在
  ABS_DIRECTION_RISK，不靠比对侧补偿。
- exclude_opening 是口径分歧不是展示变换：底稿存货其中行排除未分类历史期初，
  DSL 侧不排除；比对侧原样暴露该差异，不归一（口径分歧本身就是要暴露的）。
"""

from dataclasses import dataclass

from reports.definitions.balance_sheet import TAX_PAYABLE_FIELD


@dataclass(frozen=True)
class BalanceSheetLine:
    """会小企01表（资产负债表）一行。dsl_keys 指向 BALANCE_SHEET 定义的字段键。"""
    line_no: int
    name: str
    dsl_keys: tuple                      # DSL 字段键（多键求和）；空元组 = 官方表样固有无取数行
    display_abs: bool = False        # 官方表样以正数列示（第 19 行「减：累计折旧」）
    exclude_opening: bool = False    # 读侧排除未分类历史期初（opening_balance 来源）的存货其中行
    inventory_gap_pending: bool = False  # 存货缺分类依据时该行转待确认（仅 10-12；13 行科目不存在时走 not_applicable 不转）
    source_note: str = ""            # 行来源展示文案；空 = 通用文案


@dataclass(frozen=True)
class IncomeStatementLine:
    """会小企02表（利润表）一行。legacy_keys 指向 generate_income_statement 输出键。"""
    line_no: int
    name: str
    legacy_keys: tuple               # legacy 输出键（多键求和）；空元组 = 官方固定空行
    dsl_keys: tuple                  # INCOME_STATEMENT 字段键（多键求和）；空 = DSL 侧无对应字段
    missing_dsl: tuple = ()          # legacy 取数键里 DSL 定义缺的字段（登记缺口，比对侧跳过该行）
    financial_detail_moves: bool = False  # 是否附财务费用明细凭证号（仅第 19 行利息）
    source_note: str = ""            # 行来源展示文案；空 = 通用文案


@dataclass(frozen=True)
class CashFlowLine:
    """会小企03表（现金流量表）一行。legacy_key 沿用底稿取数小语言：
    "CFxx" 取 cf_details；元组取嵌套键；其余取顶层键；None = 无取数。"""
    line_no: int
    name: str
    legacy_key: object
    dsl_keys: tuple                  # CASH_FLOW 字段键
    display_negate: bool = False     # 官方表样支出项以正数列示（流出明细行）


# 累计折旧 abs 的方向风险登记（#162 教训：abs 掩盖方向分叉）：
# 正常贷方余额与异常借方余额经 abs 后同形，展示层无法区分；真值方向以
# DSL accumulated_depreciation（Negate，不带 abs）为准，底稿行只承载展示口径。
ABS_DIRECTION_RISK = "bs_line_19_accumulated_depreciation"


BS_SOURCE_DEFAULT = "正式科目及报表汇总"

CWBB_BALANCE_SHEET_LINES = (
    BalanceSheetLine(1, "货币资金", ("monetary_funds",)),
    BalanceSheetLine(2, "短期投资", ()),
    BalanceSheetLine(3, "应收票据", ()),
    BalanceSheetLine(4, "应收账款", ("accounts_receivable",)),
    BalanceSheetLine(5, "预付账款", ("prepayments",)),
    BalanceSheetLine(6, "应收股利", ()),
    BalanceSheetLine(7, "应收利息", ()),
    BalanceSheetLine(8, "其他应收款", ("other_receivable",)),
    BalanceSheetLine(9, "存货", ("inventory",)),
    BalanceSheetLine(10, "其中：原材料", ("raw_materials",),
                     exclude_opening=True, inventory_gap_pending=True,
                     source_note="正式库存科目，排除未细分的历史期初"),
    BalanceSheetLine(11, "在产品", ("work_in_progress",),
                     exclude_opening=True, inventory_gap_pending=True,
                     source_note="正式库存科目，排除未细分的历史期初"),
    BalanceSheetLine(12, "库存商品", ("inventory_goods",),
                     exclude_opening=True, inventory_gap_pending=True,
                     source_note="正式库存科目，排除未细分的历史期初"),
    BalanceSheetLine(13, "周转材料", ("turnover_materials",),
                     exclude_opening=True),
    BalanceSheetLine(14, "其他流动资产",
                     ("prepaid_tax", "_income_tax_overpaid", "deferred_assets")),
    BalanceSheetLine(15, "流动资产合计", ("total_current_assets",)),
    BalanceSheetLine(16, "长期债券投资", ()),
    BalanceSheetLine(17, "长期股权投资", ()),
    BalanceSheetLine(18, "固定资产原价", ("fixed_assets_original",)),
    BalanceSheetLine(19, "减：累计折旧", ("accumulated_depreciation",), display_abs=True),
    BalanceSheetLine(20, "固定资产账面价值", ("fixed_assets_net",)),
    BalanceSheetLine(21, "在建工程", ()),
    BalanceSheetLine(22, "工程物资", ()),
    BalanceSheetLine(23, "固定资产清理", ()),
    BalanceSheetLine(24, "生产性生物资产", ()),
    BalanceSheetLine(25, "无形资产", ("intangible_assets_net",)),
    BalanceSheetLine(26, "开发支出", ()),
    BalanceSheetLine(27, "长期待摊费用", ()),
    BalanceSheetLine(28, "其他非流动资产", ()),
    BalanceSheetLine(29, "非流动资产合计", ("total_non_current_assets",)),
    BalanceSheetLine(30, "资产合计", ("total_assets",)),
    BalanceSheetLine(31, "短期借款", ("short_term_borrowings",)),
    BalanceSheetLine(32, "应付票据", ()),
    BalanceSheetLine(33, "应付账款", ("accounts_payable",)),
    BalanceSheetLine(34, "预收账款", ("advance_receipts",)),
    BalanceSheetLine(35, "应付职工薪酬", ("salaries_payable",)),
    BalanceSheetLine(36, "应交税费", (TAX_PAYABLE_FIELD,)),
    BalanceSheetLine(37, "应付利息", ()),
    BalanceSheetLine(38, "应付利润", ()),
    BalanceSheetLine(39, "其他应付款", ("other_payable",)),
    BalanceSheetLine(40, "其他流动负债", ()),
    BalanceSheetLine(41, "流动负债合计", ("total_current_liabilities",)),
    BalanceSheetLine(42, "长期借款", ("long_term_borrowings",)),
    BalanceSheetLine(43, "长期应付款", ()),
    BalanceSheetLine(44, "递延收益", ()),
    BalanceSheetLine(45, "其他非流动负债", ()),
    BalanceSheetLine(46, "非流动负债合计", ("total_non_current_liabilities",)),
    BalanceSheetLine(47, "负债合计", ("total_liabilities",)),
    BalanceSheetLine(48, "实收资本（或股本）", ("paid_in_capital",)),
    BalanceSheetLine(49, "资本公积", ("capital_reserve",)),
    BalanceSheetLine(50, "盈余公积", ("surplus_reserve",)),
    BalanceSheetLine(51, "未分配利润", ("retained_earnings", "period_profit")),
    BalanceSheetLine(52, "所有者权益（或股东权益）合计", ("total_equity",)),
    BalanceSheetLine(53, "负债和所有者权益（或股东权益）总计", ("total_liabilities_and_equity",)),
)

IS_SOURCE_DEFAULT = "正式损益凭证发生额，排除月结年结"

CWBB_INCOME_STATEMENT_LINES = (
    IncomeStatementLine(1, "一、营业收入", ("revenue",), ("revenue",)),
    IncomeStatementLine(2, "减：营业成本", ("cost_of_goods_sold",), ("cost_of_goods_sold",)),
    IncomeStatementLine(3, "税金及附加", ("tax_surcharges",), ("tax_surcharges",)),
    IncomeStatementLine(4, "其中：消费税", ("consumption_tax",), ("consumption_tax",)),
    IncomeStatementLine(5, "营业税", (), ()),
    IncomeStatementLine(6, "城市维护建设税", ("urban_construction_tax_l1",), ("urban_construction_tax_l1",)),
    IncomeStatementLine(7, "资源税", ("resource_tax",), ("resource_tax",)),
    IncomeStatementLine(8, "土地增值税", ("land_appreciation_tax",), ("land_appreciation_tax",)),
    IncomeStatementLine(9, "城镇土地使用税、房产税、车船税、印花税",
                        ("property_tax", "land_use_tax", "vehicle_vessel_tax", "stamp_tax"),
                        ("property_tax", "land_use_tax", "vehicle_vessel_tax", "stamp_tax")),
    IncomeStatementLine(10, "教育费附加、矿产资源补偿费、排污费",
                        ("education_surcharge_l1", "local_education_surcharge_l1", "environmental_tax"),
                        ("education_surcharge_l1", "local_education_surcharge_l1"),
                        missing_dsl=("environmental_tax",)),
    IncomeStatementLine(11, "销售费用", ("selling_expenses",), ("selling_expenses",)),
    IncomeStatementLine(12, "其中：商品维修费", ("goods_repair",), ("goods_repair",)),
    IncomeStatementLine(13, "广告费和业务宣传费", ("advertising",), ("advertising",)),
    IncomeStatementLine(14, "管理费用", ("administrative_expenses",), ("administrative_expenses",)),
    IncomeStatementLine(15, "其中：开办费", ("startup",), ("startup",)),
    IncomeStatementLine(16, "业务招待费", ("entertainment",), ("entertainment",)),
    IncomeStatementLine(17, "研究费用", ("research",), ("research",)),
    IncomeStatementLine(18, "财务费用", ("financial_expenses",), ("financial_expenses",)),
    IncomeStatementLine(19, "其中：利息费用（收入以“-”号填列）", ("interest_net_expense",),
                        ("interest_net_expense",),
                        financial_detail_moves=True,
                        source_note="用户确认的银行业务6603分录，含冲红，收入以负号列示"),
    IncomeStatementLine(20, "加：投资收益（损失以“-”号填列）", (), ()),
    IncomeStatementLine(21, "二、营业利润（亏损以“-”号填列）", ("operating_profit",), ("operating_profit",)),
    IncomeStatementLine(22, "加：营业外收入", ("non_operating_income",), ("non_operating_income",)),
    IncomeStatementLine(23, "其中：政府补助", (), ()),
    IncomeStatementLine(24, "减：营业外支出", ("non_operating_expense",), ("non_operating_expense",)),
    IncomeStatementLine(25, "其中：坏账损失", (), ()),
    IncomeStatementLine(26, "无法收回的长期债券投资损失", (), ()),
    IncomeStatementLine(27, "无法收回的长期股权投资损失", (), ()),
    IncomeStatementLine(28, "自然灾害等不可抗力因素造成的损失", (), ()),
    IncomeStatementLine(29, "税收滞纳金", ("tax_late_fee",), ("tax_late_fee",)),
    IncomeStatementLine(30, "三、利润总额（亏损总额以“-”号填列）", ("gross_profit_total",), ("gross_profit_total",)),
    IncomeStatementLine(31, "减：所得税费用", ("income_tax_expense",), ("income_tax_expense",)),
    IncomeStatementLine(32, "四、净利润（净亏损以“-”号填列）", ("net_profit",), ("net_profit",)),
)

CWBB_CASH_FLOW_LINES = (
    CashFlowLine(1, "销售产成品、商品、提供劳务收到的现金", "CF01", ("CF01",)),
    CashFlowLine(2, "收到其他与经营活动有关的现金", "CF02", ("CF02",)),
    CashFlowLine(3, "购买原材料、商品、接受劳务支付的现金", "CF03", ("CF03",), display_negate=True),
    CashFlowLine(4, "支付的职工薪酬", "CF04", ("CF04",), display_negate=True),
    CashFlowLine(5, "支付的税费", "CF05", ("CF05",), display_negate=True),
    CashFlowLine(6, "支付其他与经营活动有关的现金", "CF06", ("CF06",), display_negate=True),
    CashFlowLine(7, "经营活动产生的现金流量净额", ("operating_activities", "net"), ("net_operating",)),
    CashFlowLine(8, "收回短期投资、长期债券投资和长期股权投资收到的现金", "CF08", ("CF08",)),
    CashFlowLine(9, "取得投资收益收到的现金", "CF09", ("CF09",)),
    CashFlowLine(10, "处置固定资产、无形资产和其他非流动资产收回的现金净额", "CF10", ("CF10",)),
    CashFlowLine(11, "短期投资、长期债券投资和长期股权投资支付的现金", "CF11", ("CF11",), display_negate=True),
    CashFlowLine(12, "购建固定资产、无形资产和其他非流动资产支付的现金", "CF12", ("CF12",), display_negate=True),
    CashFlowLine(13, "投资活动产生的现金流量净额", ("investing_activities", "net"), ("net_investing",)),
    CashFlowLine(14, "取得借款收到的现金", "CF14", ("CF14",)),
    CashFlowLine(15, "吸收投资者投资收到的现金", "CF15", ("CF15",)),
    CashFlowLine(16, "偿还借款本金支付的现金", "CF16", ("CF16",), display_negate=True),
    CashFlowLine(17, "偿还借款利息支付的现金", "CF17", ("CF17",), display_negate=True),
    CashFlowLine(18, "分配利润支付的现金", "CF18", ("CF18",), display_negate=True),
    CashFlowLine(19, "筹资活动产生的现金流量净额", ("financing_activities", "net"), ("net_financing",)),
    CashFlowLine(20, "四、现金净增加额", "net_cash_flow", ("net_cash_flow",)),
    CashFlowLine(21, "加：期初现金余额", "beginning_cash_balance", ("beginning_cash",)),
    CashFlowLine(22, "五、期末现金余额", "ending_cash_balance", ("ending_cash",)),
)

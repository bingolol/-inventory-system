"""科目代码唯一真相源（账套常量）。

本文件是全仓科目代码的唯一权威：
- ``CHART_OF_ACCOUNTS``：账套播种清单（科目编码、名称、账户类型），由
  ``finance_integration.get_or_create_ledger_id`` 播种 LedgerAccount，禁止在
  其他模块另写平行账套。
- 模块级命名常量：业务代码引用科目一律 ``from account_codes import ACCOUNTS_PAYABLE``
  这样写，不再散写字面量（"2202"）；漂移由 tests/unit/test_account_codes.py
  双向一致性测试拦截。

规则归属见 docs/架构/单一真相源原则.md §2.6；护栏 G-31（散写科目字面量拦截）
为规划中的后期改造，落地前存量代码暂按原样保留。
"""
from __future__ import annotations

# ── 账套播种清单（科目编码、名称、账户类型）──

CHART_OF_ACCOUNTS = [
    # 资产类
    ("1001", "库存现金", "asset"),
    ("1002", "银行存款", "asset"),
    ("1122", "应收账款", "asset_receivable"),
    ("1123", "预付账款", "asset_prepaid"),
    ("1221", "其他应收款", "asset"),
    ("1403", "原材料", "asset"),
    ("1405", "库存商品", "asset"),
    ("1601", "固定资产", "asset"),
    ("1602", "累计折旧", "asset_contra"),
    ("1701", "无形资产", "asset"),
    ("1702", "累计摊销", "asset_contra"),
    ("1901", "待处理财产损溢", "asset"),  # 盘盈盘亏中转科目（修复 #8）
    # 负债类
    ("2001", "短期借款", "liability"),
    ("2202", "应付账款", "liability_payable"),
    ("2203", "预收账款", "liability_advance"),
    ("2211", "应付职工薪酬", "liability"),
    ("2221", "应交税费", "liability"),
    ("222101", "应交增值税-销项税额", "liability"),
    ("222102", "应交增值税-进项税额", "liability"),
    ("222103", "应交增值税-小规模", "liability"),
    ("222106", "应交增值税-转出未交增值税", "liability"),
    ("222107", "未交增值税", "liability"),
    ("222105", "应交所得税", "liability"),
    ("222108", "应交个人所得税", "liability"),  # 代扣员工个税(业务因果链 E)
    ("222110", "应交城市维护建设税", "liability"),
    ("222111", "应交教育费附加", "liability"),
    ("222112", "应交地方教育附加", "liability"),
    ("222113", "应交消费税", "liability"),
    ("222114", "应交资源税", "liability"),
    ("222115", "应交土地增值税", "liability"),
    ("222116", "应交房产税", "liability"),
    ("222117", "应交城镇土地使用税", "liability"),
    ("222118", "应交车船税", "liability"),
    ("222119", "应交印花税", "liability"),
    ("222120", "应交环境保护税", "liability"),
    ("2241", "其他应付款", "liability"),
    ("2501", "长期借款", "liability"),
    # 权益类
    ("3001", "实收资本", "equity"),
    ("3002", "资本公积", "equity"),
    ("3004", "利润分配—未分配利润", "equity"),  # 以前年度损益调整结转（#71）
    ("3101", "盈余公积", "equity"),
    ("4103", "本年利润", "equity"),
    ("4104", "利润分配", "equity"),
    # 成本类（对象化归集中转，BS 存货类列示；不在月结损益结转清单，见 docs/adr/0007）
    ("4001", "生产成本", "asset"),
    # 损益类
    ("6001", "主营业务收入", "income"),
    ("6051", "其他业务收入", "income"),
    ("6111", "资产处置收益", "income"),
    ("6401", "主营业务成本", "expense"),
    ("6403", "税金及附加", "expense"),
    ("640301", "税金及附加-消费税", "expense"),
    ("640302", "税金及附加-城市维护建设税", "expense"),
    ("640303", "税金及附加-教育费附加", "expense"),
    ("640304", "税金及附加-地方教育附加", "expense"),
    ("640305", "税金及附加-资源税", "expense"),
    ("640306", "税金及附加-土地增值税", "expense"),
    ("640307", "税金及附加-房产税", "expense"),
    ("640308", "税金及附加-城镇土地使用税", "expense"),
    ("640309", "税金及附加-车船税", "expense"),
    ("640310", "税金及附加-印花税", "expense"),
    ("640311", "税金及附加-环境保护税", "expense"),
    ("6601", "管理费用", "expense"),
    ("6602", "销售费用", "expense"),
    ("6603", "财务费用", "expense"),
    ("6701", "营业外支出", "expense"),
    ("6301", "营业外收入-税收减免", "income"),  # 增值税减免转入（财税〔2008〕151号）
    ("6711", "营业外支出—税收滞纳金", "expense"),
    ("6801", "所得税费用", "expense"),
    ("6901", "以前年度损益调整", "expense"),  # 跨年补提所得税过渡科目（#71）
]

# 科目编码 → 科目名称（由 CHART_OF_ACCOUNTS 派生，需要"1403 原材料"这类展示文案时用它，
# 不要在调用点抄名称）
ACCOUNT_NAME_BY_CODE = {code: name for code, name, _atype in CHART_OF_ACCOUNTS}

# ── 命名常量（与 CHART_OF_ACCOUNTS 一一对应，双向一致性测试强制同步）──

# 资产类
CASH_ON_HAND = "1001"  # 库存现金
BANK_DEPOSITS = "1002"  # 银行存款
ACCOUNTS_RECEIVABLE = "1122"  # 应收账款
PREPAYMENTS = "1123"  # 预付账款
OTHER_RECEIVABLES = "1221"  # 其他应收款
RAW_MATERIALS = "1403"  # 原材料
INVENTORY_GOODS = "1405"  # 库存商品
FIXED_ASSETS = "1601"  # 固定资产
ACCUMULATED_DEPRECIATION = "1602"  # 累计折旧
INTANGIBLE_ASSETS = "1701"  # 无形资产
ACCUMULATED_AMORTIZATION = "1702"  # 累计摊销
PENDING_PROPERTY_GAINS_LOSSES = "1901"  # 待处理财产损溢

# 负债类
SHORT_TERM_LOANS = "2001"  # 短期借款
ACCOUNTS_PAYABLE = "2202"  # 应付账款
ADVANCES_FROM_CUSTOMERS = "2203"  # 预收账款
PAYROLL_PAYABLE = "2211"  # 应付职工薪酬
TAXES_PAYABLE = "2221"  # 应交税费（父科目，不直接入账）
VAT_OUTPUT = "222101"  # 应交增值税-销项税额
VAT_INPUT = "222102"  # 应交增值税-进项税额
VAT_SMALL_SCALE = "222103"  # 应交增值税-小规模
INCOME_TAX_PAYABLE = "222105"  # 应交所得税
VAT_UNPAID_TRANSFER = "222106"  # 应交增值税-转出未交增值税
VAT_UNPAID = "222107"  # 未交增值税
IIT_PAYABLE = "222108"  # 应交个人所得税
CITY_CONSTRUCTION_TAX_PAYABLE = "222110"  # 应交城市维护建设税
EDUCATION_SURCHARGE_PAYABLE = "222111"  # 应交教育费附加
LOCAL_EDUCATION_SURCHARGE_PAYABLE = "222112"  # 应交地方教育附加
CONSUMPTION_TAX_PAYABLE = "222113"  # 应交消费税
RESOURCE_TAX_PAYABLE = "222114"  # 应交资源税
LAND_VALUE_ADDED_TAX_PAYABLE = "222115"  # 应交土地增值税
PROPERTY_TAX_PAYABLE = "222116"  # 应交房产税
URBAN_LAND_USE_TAX_PAYABLE = "222117"  # 应交城镇土地使用税
VEHICLE_AND_VESSEL_TAX_PAYABLE = "222118"  # 应交车船税
STAMP_DUTY_PAYABLE = "222119"  # 应交印花税
ENVIRONMENTAL_PROTECTION_TAX_PAYABLE = "222120"  # 应交环境保护税
OTHER_PAYABLES = "2241"  # 其他应付款
LONG_TERM_LOANS = "2501"  # 长期借款

# 权益类
PAID_IN_CAPITAL = "3001"  # 实收资本
RETAINED_EARNINGS = "3004"  # 利润分配—未分配利润（以前年度损益调整结转）
CAPITAL_RESERVE = "3002"  # 资本公积（《小企业会计准则》附录编号；原账套用 4001，4001 已让位给生产成本）
SURPLUS_RESERVE = "3101"  # 盈余公积（《小企业会计准则》附录编号；原账套用 4101，4101 留给附录成本类 制造费用）
PROFIT_FOR_YEAR = "4103"  # 本年利润
PROFIT_DISTRIBUTION = "4104"  # 利润分配

# 成本类
PRODUCTION_COST = "4001"  # 生产成本（项目归集中转：借 4001/贷 1403 或 1405 领用；借 6401/贷 4001 结转）

# 已退役编号（不参与账套播种，仅登记历史口径）：编号让给别的科目或彻底停用后登记在这里，
# 供知识规则的历史版本校验自己的关联目标，也让 G-31 把散写指回登记表而不是账套清单。
RETIRED_ACCOUNT_CODES = {
    "4101": "盈余公积（2026-11-02 起改用附录编号 3101）",
    "222104": "应交附加税（2026-10-28 起停用；附加税按 222110/222111/222112 分项过账，"
              "本编号不再借给其他科目）",
}

# 权益类中累计损益类科目：借方余额表示亏损，不是对任何人的债权，按会计口径以负数
# 列示于权益侧。重分类到资产侧会把亏损变成资产，资产与权益同时虚增。
LOSS_CARRYING_EQUITY_CODES = frozenset({PROFIT_FOR_YEAR, PROFIT_DISTRIBUTION, RETAINED_EARNINGS})

# 损益类
MAIN_BUSINESS_INCOME = "6001"  # 主营业务收入
OTHER_BUSINESS_INCOME = "6051"  # 其他业务收入
ASSET_DISPOSAL_GAINS = "6111"  # 资产处置收益
MAIN_BUSINESS_COST = "6401"  # 主营业务成本
TAXES_AND_SURCHARGES_EXPENSE = "6403"  # 税金及附加
TAX_SURCHARGE_CONSUMPTION = "640301"  # 税金及附加-消费税
TAX_SURCHARGE_CITY_CONSTRUCTION = "640302"  # 税金及附加-城市维护建设税
TAX_SURCHARGE_EDUCATION = "640303"  # 税金及附加-教育费附加
TAX_SURCHARGE_LOCAL_EDUCATION = "640304"  # 税金及附加-地方教育附加
TAX_SURCHARGE_RESOURCE = "640305"  # 税金及附加-资源税
TAX_SURCHARGE_LAND_VALUE_ADDED = "640306"  # 税金及附加-土地增值税
TAX_SURCHARGE_PROPERTY = "640307"  # 税金及附加-房产税
TAX_SURCHARGE_URBAN_LAND_USE = "640308"  # 税金及附加-城镇土地使用税
TAX_SURCHARGE_VEHICLE_AND_VESSEL = "640309"  # 税金及附加-车船税
TAX_SURCHARGE_STAMP_DUTY = "640310"  # 税金及附加-印花税
TAX_SURCHARGE_ENVIRONMENTAL = "640311"  # 税金及附加-环境保护税
ADMINISTRATIVE_EXPENSES = "6601"  # 管理费用
SELLING_EXPENSES = "6602"  # 销售费用
FINANCIAL_EXPENSES = "6603"  # 财务费用
NON_OPERATING_INCOME = "6301"  # 营业外收入-税收减免（资产处置净收益/减免转入共用）
NON_OPERATING_EXPENSES = "6701"  # 营业外支出
TAX_LATE_FEE_EXPENSE = "6711"  # 营业外支出—税收滞纳金
INCOME_TAX_EXPENSE = "6801"  # 所得税费用
PRIOR_YEAR_INCOME_TAX_ADJUSTMENT = "6901"  # 以前年度损益调整

# ── 业务子集与派生校验正则（schema pattern 从这里生成，不在各接口手写科目集合）──

# 盘盈审批转销的贷方科目：冲减管理费用或计入营业外收入
GAIN_ACCOUNT_CODES = (ADMINISTRATIVE_EXPENSES, NON_OPERATING_INCOME)
GAIN_ACCOUNT_PATTERN = "^(?:" + "|".join(GAIN_ACCOUNT_CODES) + ")$"

# 采购单可选的存货科目：维修材料入原材料、转售商品入库存商品
INVENTORY_ACCOUNT_CODES = (RAW_MATERIALS, INVENTORY_GOODS)
INVENTORY_ACCOUNT_PATTERN = "^(?:" + "|".join(INVENTORY_ACCOUNT_CODES) + ")$"

# ── 现金流分类的科目族（按账套清单派生，不手列常量）──
#
# 手动流水没有业务单据，对方科目就是它的业务事实：借款→筹资、资产类→投资、
# 其余→经营（CAS 31：无投资/筹资证据的现金流列经营活动）。族必须从
# CHART_OF_ACCOUNTS 派生——新增一个投资/筹资科目却漏进常量表，就会静默落进
# 「其余→经营」，分类被悄悄改写。
FINANCING_ACCOUNT_CODES = frozenset(
    code for code, _name, _kind in CHART_OF_ACCOUNTS
    if code in (SHORT_TERM_LOANS, LONG_TERM_LOANS)
)
INVESTING_ACCOUNT_CODES = frozenset(
    code for code, _name, _kind in CHART_OF_ACCOUNTS
    if code in (FIXED_ASSETS, INTANGIBLE_ASSETS, ASSET_DISPOSAL_GAINS)
)


def account_code_exists(code: str) -> bool:
    """科目码是否在账套播种清单里（存在性校验，不是「有没有被用过」）。

    现金流分类按对方科目派生，传一个不存在的码会静默落进「其余→经营」——
    分类看着是算出来的，起点是个错码。存在性必须显式校验。
    """
    return any(entry[0] == code for entry in CHART_OF_ACCOUNTS)

# 资产负债表「存货」行的组成科目：报表取数、数字下钻与本例判断共用这一份，
# 不得在各取数点各抄一套（抄漏一项，下钻加总就与报表行金额对不上）。
#
# 附录科目、本账套未建账的那一份单独列在这里：不进 CHART_OF_ACCOUNTS 播种（账套
# 里没有这个科目），也不立标量常量（`tests/unit/test_account_codes.py` 要求每个标量
# 科目常量都能在账套里查到，立一个就等于谎称 1411 已建账，会被判为平行真相源）。
# 编号与名称只在这里写一次，取数点、下钻组成项与规则库标签都从它派生。
APPENDIX_UNSEEDED_ACCOUNTS = (
    ("1411", "周转材料"),
)
# 编号 → 名称：知识规则库的期望目标标签用这份（报表引用了它，得逼规则库保持显式缺口）
APPENDIX_UNSEEDED_LABELS = dict(APPENDIX_UNSEEDED_ACCOUNTS)
# 名称 → 编号：业务文件按概念取号，不在各自文件里重抄字面量
APPENDIX_UNSEEDED_CODES = {name: code for code, name in APPENDIX_UNSEEDED_ACCOUNTS}

INVENTORY_COMPONENT_CODES = (
    RAW_MATERIALS, PRODUCTION_COST, INVENTORY_GOODS,
    APPENDIX_UNSEEDED_CODES["周转材料"],
)

# 历史账套口径的编号：现役账套不建这些号，但旧版本规则正文与下钻要认得它们。
# 1402 在旧科目表里是「在产品」，《小企业会计准则》附录里 1402 是在途物资，
# 现役口径（2026-11-02 起的 v2 规则正文）改由 4001 生产成本期末借方余额反映在产品。
# 用字典承载而不是落成标量常量：`tests/unit/test_account_codes.py` 要求每个标量
# 科目常量都能在 CHART_OF_ACCOUNTS 查到，这些号本账套没有，立常量等于谎称它在。
# 两套存货口径的分工写在这里，取值点按概念名引用，不在各文件里重抄编号。
LEGACY_ACCOUNT_CODES = {
    "在产品": "1402",
}

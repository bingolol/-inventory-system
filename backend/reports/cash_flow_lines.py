"""现金流量表（会小企03表）命名真相源 — 项目码、行次、官方名称、展示键的唯一出处。

同一张表有四类消费方，各自只需要其中一部分，但「CF03 是第 3 行、官方叫
『购买原材料、商品、接受劳务支付的现金』」这件事只能有一份：

- 分类器（crud/finance/cash_flow_classifier.py）：流水归到哪个项目码；
- DSL（reports/definitions/cash_flow.py）：引擎按项目码取数；
- 底稿映射（reports/cwbb_lines.py）：行次、官方名称、支出项正数列示；
- 知识规则（knowledge/report_rows.py）：行次到取数键。

设计约束：
- **官方名称与展示名称分开声明。** DSL 字段名给引擎与下钻用短名（「收回投资
  收到的现金」），底稿必须逐字使用官方表样全称（「收回短期投资、长期债券投资
  和长期股权投资收到的现金」）。两者不同不是笔误，是两份契约，因此同时写在
  一个条目里，谁也不许另抄一份。
- **计算行不参与分类。** 净额与期初/期末行由其它行算出，没有流水能直接归到
  它们身上；`classifiable=False` 是这条事实的显式声明，分类器的项目码集合
  由它过滤得到。
- **支出项正数列示是官方表样口径**，不是真值派生：流水金额带符号（流出为负），
  底稿按官方表样以正数列示，`display_negate` 声明这个变换。
"""

from dataclasses import dataclass

from enums import FlowCategory

# 三个活动段的取值直接来自 enums.FlowCategory，不在这里另写一份字面量集合。
_ACTIVITIES = (FlowCategory.OPERATING, FlowCategory.INVESTING,
               FlowCategory.FINANCING)


@dataclass(frozen=True)
class CashFlowItem:
    """现金流量表一行：官方行次 + 项目码 + 官方名称 + DSL 展示名。"""

    line_no: int
    code: str                      # 项目码；计算行用 DSL 字段键（如 net_operating）
    official_name: str             # 官方表样行名，逐字使用
    display_name: str              # DSL 字段名（引擎与下钻用短名）
    display_negate: bool = False   # 官方表样支出项以正数列示
    classifiable: bool = True      # 有流水能直接归到本项目码；计算行为 False
    activity: str = ""             # operating / investing / financing / summary


# 官方表样的 22 行；顺序即行次，不再另写一份行次表。
CASH_FLOW_ITEMS = (
    CashFlowItem(1, "CF01", "销售产成品、商品、提供劳务收到的现金",
                 "销售产成品、商品、提供劳务收到的现金", activity="operating"),
    CashFlowItem(2, "CF02", "收到其他与经营活动有关的现金",
                 "收到其他与经营活动有关的现金", activity="operating"),
    CashFlowItem(3, "CF03", "购买原材料、商品、接受劳务支付的现金",
                 "购买原材料、商品、接受劳务支付的现金",
                 display_negate=True, activity="operating"),
    CashFlowItem(4, "CF04", "支付的职工薪酬",
                 "支付的职工薪酬", display_negate=True, activity="operating"),
    CashFlowItem(5, "CF05", "支付的税费",
                 "支付的税费", display_negate=True, activity="operating"),
    CashFlowItem(6, "CF06", "支付其他与经营活动有关的现金",
                 "支付其他与经营活动有关的现金", display_negate=True, activity="operating"),
    CashFlowItem(7, "net_operating", "经营活动产生的现金流量净额",
                 "经营活动现金流量净额", classifiable=False, activity="operating"),
    CashFlowItem(8, "CF08", "收回短期投资、长期债券投资和长期股权投资收到的现金",
                 "收回投资收到的现金", activity="investing"),
    CashFlowItem(9, "CF09", "取得投资收益收到的现金",
                 "取得投资收益收到的现金", activity="investing"),
    CashFlowItem(10, "CF10", "处置固定资产、无形资产和其他非流动资产收回的现金净额",
                 "处置固定资产、无形资产收回的现金净额", activity="investing"),
    CashFlowItem(11, "CF11", "短期投资、长期债券投资和长期股权投资支付的现金",
                 "投资支付的现金", display_negate=True, activity="investing"),
    CashFlowItem(12, "CF12", "购建固定资产、无形资产和其他非流动资产支付的现金",
                 "购建固定资产、无形资产支付的现金",
                 display_negate=True, activity="investing"),
    CashFlowItem(13, "net_investing", "投资活动产生的现金流量净额",
                 "投资活动现金流量净额", classifiable=False, activity="investing"),
    CashFlowItem(14, "CF14", "取得借款收到的现金",
                 "取得借款收到的现金", activity="financing"),
    CashFlowItem(15, "CF15", "吸收投资者投资收到的现金",
                 "吸收投资者投资收到的现金", activity="financing"),
    CashFlowItem(16, "CF16", "偿还借款本金支付的现金",
                 "偿还借款本金支付的现金", display_negate=True, activity="financing"),
    CashFlowItem(17, "CF17", "偿还借款利息支付的现金",
                 "偿还借款利息支付的现金", display_negate=True, activity="financing"),
    CashFlowItem(18, "CF18", "分配利润支付的现金",
                 "分配利润支付的现金", display_negate=True, activity="financing"),
    CashFlowItem(19, "net_financing", "筹资活动产生的现金流量净额",
                 "筹资活动现金流量净额", classifiable=False, activity="financing"),
    CashFlowItem(20, "net_cash_flow", "四、现金净增加额",
                 "现金净增加额", classifiable=False, activity="summary"),
    CashFlowItem(21, "beginning_cash", "加：期初现金余额",
                 "期初现金及现金等价物余额", classifiable=False, activity="summary"),
    CashFlowItem(22, "ending_cash", "五、期末现金余额",
                 "期末现金及现金等价物余额", classifiable=False, activity="summary"),
)

# 项目码 → 官方行次；分类器用它把流水归到行，底稿用它反查。
CF_LINE_MAP = {item.code: item.line_no for item in CASH_FLOW_ITEMS if item.classifiable}

# 可分类项目码（按行次顺序）：分类器的合法返回值集合。
CF_CLASSIFIABLE_CODES = tuple(item.code for item in CASH_FLOW_ITEMS if item.classifiable)

# 支出项：流水金额为负，官方表样以正数列示。
CF_OUTFLOW_CODES = frozenset(item.code for item in CASH_FLOW_ITEMS if item.display_negate)

# 各活动段的明细项目码：净额行与合计行由它们派生，顺序即行次。
CF_ACTIVITY_CODES = {
    activity: tuple(item.code for item in CASH_FLOW_ITEMS
                    if item.activity == activity and item.classifiable)
    for activity in _ACTIVITIES
}

# 净额行 → 组成它的明细项目码。四个键与 DSL 字段键一致，装配层按它展开取数。
CF_NET_CODES = {
    "net_operating": CF_ACTIVITY_CODES[FlowCategory.OPERATING],
    "net_investing": CF_ACTIVITY_CODES[FlowCategory.INVESTING],
    "net_financing": CF_ACTIVITY_CODES[FlowCategory.FINANCING],
    "net_cash_flow": (CF_ACTIVITY_CODES[FlowCategory.OPERATING]
                      + CF_ACTIVITY_CODES[FlowCategory.INVESTING]
                      + CF_ACTIVITY_CODES[FlowCategory.FINANCING]),
}

# 官方行名 → 项目码，供知识规则与外部按名称核对。
CF_OFFICIAL_NAME_BY_CODE = {item.code: item.official_name for item in CASH_FLOW_ITEMS}
CF_CODE_BY_LINE = {item.line_no: item.code for item in CASH_FLOW_ITEMS}

"""带层级真相源列的显式缺口清单（#208 地基片）

「没有声明」这件事必须有一个能对话的位置，而不是靠绿灯暗示完整。所以每一列
未进血缘都要在这里落一条带结论的行；门禁（tests/invariants/test_coverage_gaps_208.py）
与出图工具（scripts/draw_lineage.py）都读这一份，**全仓不许有第二套豁免通道**：
把某列从清单删掉不等于它被豁免，只会让「每个未声明列都要有结论」那条断言变红。

结论只有三档，取值由 gap_rows() 的校验把住：
- 待补            数字/业务事实真相源，后续片补 @writes/@reads/@derives 声明
- 退出-非真相源    状态位、主数据文本这类不是数值真相源的列，按 #206 口径永久退出
- 退出-候选退役    生产代码零引用，退役与否由 #209 重建时的实测定夺

层级不写在这里：字段名后缀 _l1~_l4 是层级唯一真相（#204），清单只记结论。

载体选 Python 模块而不是 YAML（同 #36 的 backend/data/knowledge_rules/gaps.yaml 对比）：
inventory.spec 的 datas 只收 backend/*.py 与 routers/schemas/crud/domain/commands，
backend/data/ 不进桌面版产物；#36 走 YAML 不出事是因为它是种子入库、门禁读库不读文件。
本清单要被启动硬约束链上的门禁读，必须在打包可达的那一侧——#206 把扫描器从 tests/
搬进 backend/ 就是同一个病。
"""
from __future__ import annotations

from dataclasses import dataclass

#: 三档结论的唯一合法取值集合
CONCLUSION_PENDING = "待补"
CONCLUSION_EXIT_NOT_TRUTH = "退出-非真相源"
CONCLUSION_EXIT_RETIRE = "退出-候选退役"
CONCLUSIONS = (CONCLUSION_PENDING, CONCLUSION_EXIT_NOT_TRUTH, CONCLUSION_EXIT_RETIRE)

#: 行数下限。清单最终只留「退出」两档（12 零引用 + 7 非真相源 = 19 行），所以
#: 下限取 15：低到不会在收尾时误红，又足以抓住「清单被清空导致覆盖断言永真」。
MIN_GAP_ROWS = 15


@dataclass(frozen=True)
class GapRow:
    """一条缺口：列名 + 结论档 + 中文理由 + 判据来源。"""
    column: str        # "Model.field"，必须能在 ORM 映射里查到
    conclusion: str    # CONCLUSIONS 之一
    reason: str        # 空串按「未填」处理，门禁拦
    evidence: str      # 结论凭什么下：代码位置或判据命令


def _pending(column: str, reason: str, evidence: str) -> GapRow:
    return GapRow(column, CONCLUSION_PENDING, reason, evidence)


def _exit_not_truth(column: str, reason: str) -> GapRow:
    return GapRow(column, CONCLUSION_EXIT_NOT_TRUTH, reason,
                  "#206 同类判据：状态位与主数据文本不是数值真相源，列引用形式也不接受")


def _zero_ref(column: str, reason: str) -> GapRow:
    return GapRow(column, CONCLUSION_EXIT_RETIRE, reason,
                  "python backend/truth_source_scanner.py --stats 主口径零引用"
                  "（backend/ + mcp_server/ 无属性访问、无关键字实参、无同名字符串）")


_STATS = "python backend/truth_source_scanner.py --stats"

GAP_ROWS: tuple[GapRow, ...] = (
    # ═══ 增值税 / 所得税 / 附加税申报表（L1 录入与测算槽位，#208 片3 补声明）═══
    _pending("VATDeclaration.total_revenue_l1",
             "本期销售额是申报与开票核对的数字真相源，DeclareVAT 申报时固化", _STATS),
    _pending("VATDeclaration.output_tax_l1",
             "销项税额=本期销项发票票面税额合计，是申报口径的数字真相源", _STATS),
    _pending("VATDeclaration.input_tax_l1",
             "进项税额=已认证专票可抵扣税额合计，是申报口径的数字真相源", _STATS),
    _pending("VATDeclaration.vat_payable_l1",
             "计算建议应纳增值税，缺申报证时是缴款基准的回落值", _STATS),
    _pending("VATDeclaration.declared_vat_l1",
             "申报表上的实际应缴数，是「申报事实」这一真相源的载体（nullable=缺证）", _STATS),
    _pending("VATDeclaration.carry_forward_l1",
             "期末留抵税额进入下期抵扣链，是数字真相源", _STATS),
    _pending("IncomeTaxDeclaration.operating_revenue_l1",
             "A200000 营业收入行次，申报口径数字真相源", _STATS),
    _pending("IncomeTaxDeclaration.operating_cost_l1",
             "A200000 营业成本行次，申报口径数字真相源", _STATS),
    _pending("IncomeTaxDeclaration.tax_and_surcharge_l1",
             "A200000 税金及附加行次，申报口径数字真相源", _STATS),
    _pending("IncomeTaxDeclaration.operating_expenses_l1",
             "A200000 期间费用行次，申报口径数字真相源", _STATS),
    _pending("IncomeTaxDeclaration.actual_profit_l1",
             "A200000 实际利润额行次，是所得税测算的输入真相源", _STATS),
    _pending("IncomeTaxDeclaration.tax_rate_l1",
             "申报表录入侧税率槽位（值由系统测算填充，不冒充外部申报值）", _STATS),
    _pending("IncomeTaxDeclaration.tax_payable_l1",
             "申报口径应纳税额=实际应纳+减免，数字真相源", _STATS),
    _pending("IncomeTaxDeclaration.reduction_amount_l1",
             "减免所得税额直接影响应缴数，数字真相源", _STATS),
    _pending("IncomeTaxDeclaration.actual_tax_payable_l1",
             "A200000 实际应纳所得税额，缴款与退税的核对基准", _STATS),
    _pending("IncomeTaxDeclaration.special_business_prepaid_l1",
             "特定业务预缴（征）所得税额，预缴抵减的输入真相源", _STATS),
    _pending("SurchargeDeclaration.vat_payable_l1",
             "附加税的计税依据（取增值税申报应纳/实缴额），数字真相源", _STATS),
    _pending("SurchargeDeclaration.urban_construction_tax_l1",
             "城建税实缴额，是附加税凭证与申报核对的数字真相源", _STATS),
    _pending("SurchargeDeclaration.education_surcharge_l1",
             "教育费附加实缴额，同上", _STATS),
    _pending("SurchargeDeclaration.local_education_surcharge_l1",
             "地方教育附加实缴额，同上", _STATS),
    _pending("SurchargeDeclaration.total_l1",
             "三项附加合计，是缴费与凭证金额的对照真相源", _STATS),

    # ═══ 银行对账：对账单录入侧 L1（#208 片3）═══
    _pending("BankStatement.opening_balance_l1",
             "对账单期初余额：银行对账单原文数字，调节表的起点", "backend/commands/bank_reconcile.py:38"),
    _pending("BankStatement.closing_balance_l1",
             "对账单期末余额：调节表 statement_balance_l1 的取数来源",
             "backend/commands/bank_reconcile.py:38、backend/engine_bank_reconcile.py:121"),
    _pending("BankStatementLine.amount_l1",
             "对账单逐行发生额，银行流水与账载勾对的输入真相源", _STATS),
    _pending("BankStatementLine.transaction_date_l1",
             "对账单逐行交易日期，跨期归集与勾对按它定属期", _STATS),

    # ═══ 银行对账：调节表三算一录（L4 派生归 #208 片2，形式必须是 @derives）═══
    _pending("BankReconciliation.book_balance_l4",
             "账载余额由总账在截止时点汇总得出，属派生缓存，须以 @derives 声明源字段",
             "backend/engine_bank_reconcile.py:71、472（_read_book_balance）"),
    _pending("BankReconciliation.adjusted_book_l4",
             "调节后账载余额=账载余额±未达账项，派生缓存，须以 @derives 声明",
             "backend/engine_bank_reconcile.py:345、364"),
    _pending("BankReconciliation.adjusted_statement_l4",
             "调节后对账单余额=对账单余额±未达账项，派生缓存，须以 @derives 声明",
             "backend/engine_bank_reconcile.py:346、365"),
    _pending("BankReconciliation.statement_balance_l1",
             "对账单余额快照，取对账单期末余额录入侧数字",
             "backend/engine_bank_reconcile.py:71、121"),
    _pending("ReconciliationItem.amount_l2",
             "未达账项金额由对账引擎按账载与流水差额分组算出，是引擎计算数字真相源",
             "backend/engine_bank_reconcile.py:79、252、262"),

    # ═══ 核销链（L2 引擎计算）═══
    _pending("AccountPartialReconcile.amount_l2",
             "本笔核销金额由核销引擎按剩余应付/应收分配，是应收核销进度的数字真相源",
             "backend/engine_receivable.py:_apply_reconcile"),

    # ═══ 发票与单据行（L1 票面/单据数字）═══
    _pending("InvoiceItem.quantity_l1",
             "发票行数量，票面数量的真相源", _STATS),
    _pending("InvoiceItem.unit_price_l1",
             "发票行不含税单价，票面单价的真相源", _STATS),
    _pending("InvoiceItem.tax_rate_l1",
             "发票行税率（随票面录入，不取政策主数据现值），税额复算的输入", _STATS),
    _pending("InvoiceItem.total_price_l1",
             "发票行不含税金额，票面金额真相源", _STATS),
    _pending("InvoiceItem.tax_amount_l1",
             "发票行税额，行税额口径（#104 累计尾差）的真相源", _STATS),
    _pending("InvoiceItem.amount_with_tax_l1",
             "发票行含税金额，票面价税合计真相源", _STATS),
    _pending("PurchaseItem.tax_amount_l1",
             "采购行税额，进项抵扣与成本拆分的输入真相源",
             "backend/commands/orders/_intake.py:309"),
    _pending("PurchaseItem.amount_with_tax_l1",
             "采购行含税金额，付款与应付核销的对照基准", _STATS),
    _pending("Invoice.booked_date_l1",
             "入账日期定凭证属期，跨期与月结判定的输入真相源",
             "backend/commands/orders/_invoice.py:973、backend/commands/orders/_sale.py:280"),
    _pending("Invoice.original_business_date_l1",
             "红冲/变更时保留的原单业务日期，跨期更正的日期真相源",
             "backend/commands/orders/_invoice.py:588"),
    _pending("Invoice.change_date_l1",
             "变更/红冲发生日期，定更正凭证属期", "backend/commands/orders/_invoice.py:589"),
    _pending("PersonalTransaction.amount_l1",
             "个人交易金额，个人往来与垫付归集的数字真相源", _STATS),
    _pending("PersonalTransaction.date_l1",
             "个人交易业务日期（BR-21 必填，禁止 datetime.now() 回退），属期真相源", _STATS),
    _pending("ExpensePaymentAllocation.amount_l1",
             "一笔付款分摊到各费用行的金额，费用归集与核销往来的数字真相源", _STATS),
    _pending("ProjectCostTransferItem.amount_l1",
             "项目成本结转行金额，项目成本归集的明细真相源", _STATS),
    _pending("FixedAsset.start_date_l1",
             "固定资产启用日期，折旧起始与期间分摊的计算输入",
             "backend/commands/orders/_invoice.py:1118"),
    _pending("IntangibleAsset.original_value_l1",
             "无形资产原值，摊销基数真相源",
             "backend/commands/orders/_invoice.py:1046、1078"),
    _pending("IntangibleAsset.start_date_l1",
             "无形资产启用日期，摊销起始输入", _STATS),
    _pending("PurchaseEstimateItem.quantity_l1",
             "暂估行数量，暂估入库成本的输入真相源", _STATS),
    _pending("PurchaseEstimateItem.unit_price_l1",
             "暂估行不含税单价，暂估金额计算输入", _STATS),
    _pending("PurchaseEstimateItem.total_price_l1",
             "暂估行不含税金额，暂估凭证的数字真相源", _STATS),
    _pending("SaleReturnItem.quantity_l1",
             "退货行数量，退货冲减收入与库存的计算输入", _STATS),
    _pending("SaleReturnItem.unit_price_l1",
             "退货行不含税单价，退货金额计算输入", _STATS),
    _pending("SaleReturnItem.tax_rate_l1",
             "退货行税率，红冲税额复算的输入", _STATS),
    _pending("SaleReturnItem.total_price_l1",
             "退货行不含税金额，退货凭证的数字真相源", _STATS),

    # ═══ 现金流分类编码（引擎派生，#208 片3）═══
    _pending("CashFlowTransaction.cash_flow_item_code_l2",
             "现金流项目编码由分类引擎派生，是现金流量表行次归集的计算真相源",
             "backend/crud/finance/cash_flow_classifier.py:classify_cash_flow_transaction"),

    # ═══ 第二档：非数值真相源，永久退出血缘 ═══
    _exit_not_truth("Account.taxpayer_id_l1",
                    "税号是主数据文本，不参与任何金额推导；只在报表取数时原样透出"
                    "（backend/crud/finance/cwbb_xqykjzz.py:412）"),
    _exit_not_truth("Account.taxpayer_name_l1",
                    "企业实名是主数据文本，同 tax_id 一类；报表有 name 兜底"
                    "（backend/crud/finance/cwbb_xqykjzz.py:413）"),
    _exit_not_truth("Invoice.change_type_l1",
                    "变更类型是枚举文本，取值集合由 enums 管，不是数值真相源"
                    "（backend/commands/orders/_invoice.py:587）"),
    _exit_not_truth("Invoice.review_status_l1",
                    "审核状态位，与 #206 已退出的单据状态 6 处同族；状态由审计入口写，"
                    "不进血缘接口"),
    _exit_not_truth("Invoice.review_reason_l1",
                    "审核理由是自由文本，没有数值口径可核对"),
    _exit_not_truth("Payment.tax_type",
                    "税种是枚举文本，取值在 enums 里；#206 实测把它连同 tax_period 一起"
                    "从血缘声明退出。列名没有 _l* 后缀，#204 口径下层级无真相源，"
                    "若要进血缘必须先改名（属真实账本形状变更，走重建）"),
    _exit_not_truth("Payment.tax_period",
                    "属期是期间文本而非数值真相源，同 tax_type 一批退出；改名去向同上"),

    # ═══ 第三档：生产代码零引用，退役与否随 #209 重建定夺 ═══
    _zero_ref("AccountMove.amount_tax_l2",
              "凭证头税额没有任何读写点；税额实际逐行存凭证行，凭证头这两列是形状遗留"),
    _zero_ref("AccountMove.amount_untaxed_l2",
              "同上：凭证头不含税金额无读写点，与 amount_tax_l2 成对遗留"),
    _zero_ref("AccountMoveLine.amount_currency_l2",
              "本系统单币种，凭证行原币金额从未被写入或读取"),
    _zero_ref("AccountPartialReconcile.amount_currency_l2",
              "本系统单币种，核销记录的原币金额从未被写入或读取"),
    _zero_ref("BadDebt.original_amount_l1",
              "坏账表只有建表与模型，业务代码没有创建或读取坏账记录的入口"),
    _zero_ref("BadDebt.bad_amount_l1",
              "同上，与 original_amount_l1 成对；坏账核销链尚未接入"),
    _zero_ref("PurchaseEstimate.estimate_date_l1",
              "暂估入库单头没有创建入口，整表零引用"),
    _zero_ref("PurchaseEstimate.total_amount_l1",
              "同上，与 estimate_date_l1 成对"),
    _zero_ref("PurchaseReturn.return_date_l1",
              "采购退货单这两列在生产代码里连字符串引用都没有；退货实际走红字发票链"
              "（backend/commands/orders/_invoice.py 的 red_invoice）"),
    _zero_ref("PurchaseReturn.total_with_tax_l1",
              "同上，与 return_date_l1 成对"),
    _zero_ref("SaleReturn.return_date_l1",
              "销售退货单这两列在生产代码里连字符串引用都没有；退货实际走红字发票链"),
    _zero_ref("SaleReturn.total_with_tax_l1",
              "同上，与 return_date_l1 成对"),
)


def gap_rows() -> tuple[GapRow, ...]:
    """清单的只读视图，供门禁与出图工具共用。"""
    return GAP_ROWS


def conclusions_by_column() -> dict[str, str]:
    """列名 → 结论档，出图工具给未覆盖节点打标注用。"""
    return {row.column: row.conclusion for row in GAP_ROWS}


def uncovered(undeclared_paths) -> list[str]:
    """未声明但清单里没有结论的列——这类列等于被静默豁免，必须红。"""
    covered = {row.column for row in GAP_ROWS}
    return sorted(path for path in undeclared_paths if path not in covered)

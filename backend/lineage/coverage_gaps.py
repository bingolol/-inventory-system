"""带层级真相源列的显式缺口清单（#208）

「没有声明」这件事必须有一个能对话的位置，而不是靠绿灯暗示完整。所以每一列
未进血缘的带层级列都要在这里落一条带结论的行；门禁（tests/invariants/test_coverage_gaps_208.py）
与出图工具（scripts/draw_lineage.py）都读这一份，**全仓不许有第二套豁免通道**：
把某列从清单删掉不等于它被豁免，只会让「每个未声明列都要有结论」那条断言变红。

#208 收尾后的清单只含最终结论（退出档）。三档取值里的「待补」是分片执行期的
工作档位，门禁断言它必须清零——新发现的未声明列要么当场补声明，要么以退出档
+ 理由收编，不许停在待补。

结论的合法取值由 CONCLUSIONS 把住：
- 退出-非真相源    状态位、主数据文本这类不是数值真相源的列，按 #206 口径永久退出
- 退出-候选退役    生产代码零引用（含「同名字段借用引用」的一批），退役与否由 #209
                  重建时的实测定夺

层级不写在这里：字段名后缀 _l1~_l4 是层级唯一真相（#204），清单只记结论。

载体选 Python 模块而不是 YAML（同 #36 的 backend/data/knowledge_rules/gaps.yaml 对比）：
inventory.spec 的 datas 只收 backend/*.py 与 routers/schemas/crud/domain/commands，
backend/data/ 不进桌面版产物；#36 走 YAML 不出事是因为它是种子入库、门禁读库不读文件。
本清单要被启动硬约束链上的门禁读，必须在打包可达的那一侧——#206 把扫描器从 tests/
搬进 backend/ 就是同一个病。

═══ 已声明列上的两个既有结论（对话位置，不占 GAP_ROWS 行）═══

这两类的列都已进血缘，门禁禁止已声明列占清单行，所以结论记在本文档而不进 GAP_ROWS：

1. 现金流水金额 ``CashFlowTransaction.amount_l1`` / ``BankTransaction.amount_l1``：
   外部录入数（L1），#209 已把误标 L2 的列名改为 ``_l1`` 并以 @writes/@reads 接进
   血缘声明，不在本清单。
2. ``CashFlowTransaction.flow_category_l2`` / ``BankTransaction.flow_category_l2``：
   分类由引擎按业务事实派生（#216）：唯一判定入口 ``enums.derive_flow_category``
   （FlowBusinessKind 业务事实类型 → 分类映射），列默认值已删，调用点分类字面量
   已烧尽并由 AST 守卫用例拦截复发。两列保持 @writes（派生输入 business_kind 是
   调用方归集的业务事实，非本表 _lN 后缀列，@derives 的 from_fields 判据挂不上）。
"""
from __future__ import annotations

from dataclasses import dataclass

#: 三档结论的唯一合法取值集合；待补是 #208 分片执行的工作档位，收尾后不许出现
CONCLUSION_PENDING = "待补"
CONCLUSION_EXIT_NOT_TRUTH = "退出-非真相源"
CONCLUSION_EXIT_RETIRE = "退出-候选退役"
CONCLUSIONS = (CONCLUSION_PENDING, CONCLUSION_EXIT_NOT_TRUTH, CONCLUSION_EXIT_RETIRE)

#: 行数下限。清单只收「退出」两档（7 非真相源 + 19 候选退役 = 26 行），下限取 15：
#: 低到不会在收尾时误红，又足以抓住「清单被清空导致覆盖断言永真」。
MIN_GAP_ROWS = 15


@dataclass(frozen=True)
class GapRow:
    """一条缺口：列名 + 结论档 + 中文理由 + 判据来源。"""
    column: str        # "Model.field"，必须能在 ORM 映射里查到
    conclusion: str    # CONCLUSIONS 之一
    reason: str        # 空串按「未填」处理，门禁拦
    evidence: str      # 结论凭什么下：代码位置或判据命令


def _exit_not_truth(column: str, reason: str) -> GapRow:
    return GapRow(column, CONCLUSION_EXIT_NOT_TRUTH, reason,
                  "#206 同类判据：状态位与主数据文本不是数值真相源，列引用形式也不接受")


def _zero_ref(column: str, reason: str) -> GapRow:
    return GapRow(column, CONCLUSION_EXIT_RETIRE, reason,
                  "python backend/truth_source_scanner.py --stats 主口径零引用"
                  "（backend/ + mcp_server/ 无属性访问、无关键字实参、无同名字符串）")


def _borrowed_ref(column: str, reason: str) -> GapRow:
    return GapRow(column, CONCLUSION_EXIT_RETIRE, reason,
                  "--stats 诊断口径（绑模型的同一文件共现）零引用：主口径的引用来自"
                  "兄弟表同名列借用；绑模型口径的清单由 --stats 输出并列")


GAP_ROWS: tuple[GapRow, ...] = (
    # ═══ 第二档：非数值真相源，永久退出血缘 ═══
    _exit_not_truth("BankTransactionClassification.basis_l1",
                    "认领依据是人工判断的说明文本（如「6 月对账单第 3 笔」），"
                    "不参与任何金额推导，只在认领记录里原样留痕供复核"
                    "（backend/models.py 的 BankTransactionClassification）"),
    _exit_not_truth("Account.taxpayer_id_l1",
                    "税号是主数据文本，不参与任何金额推导；只在报表取数时原样透出"
                    "（backend/crud/finance/cwbb_xqykjzz.py:412）"),
    _exit_not_truth("Account.taxpayer_name_l1",
                    "企业实名是主数据文本，同 tax_id 一类；报表有 name 兜底"
                    "（backend/crud/finance/cwbb_xqykjzz.py:413）"),
    _exit_not_truth("Account.income_tax_method_l3",
                    "经营所得征收方式是 L3 政策配置文本（deemed/audit/unset），"
                    "只在建账/账本设置写入、/api/accounts 回显；不是数值真相源，"
                    "不参与金额推导"),
    _exit_not_truth("Account.vat_filing_cycle_l3",
                    "增值税申报周期是 L3 政策配置文本（monthly/quarterly），"
                    "只在建账/账本设置写入、/api/accounts 回显；不是数值真相源"),
    _exit_not_truth("Invoice.change_type_l1",
                    "变更类型是枚举文本，取值集合由 enums 管，不是数值真相源"
                    "（backend/commands/orders/_invoice.py UpdateInvoiceHandler）"),
    _exit_not_truth("Invoice.review_status_l1",
                    "审核状态位，与 #206 已退出的单据状态 6 处同族；状态由审计入口写，"
                    "不进血缘接口"),
    _exit_not_truth("Invoice.review_reason_l1",
                    "审核理由是自由文本，没有数值口径可核对"),
    _exit_not_truth("Payment.tax_type",
                    "税种是枚举文本，取值在 enums 里；#206 实测把它连同 tax_period 一起"
                    "从血缘声明退出。列名没有 _l* 后缀，#204 口径下层级无真相源，"
                    "若要进血缘必须先改名（属真实账本形状变更，走重建，改名需求归 #209）"),
    _exit_not_truth("Payment.tax_period",
                    "属期是期间文本而非数值真相源，同 tax_type 一批退出；改名去向同上"),

    # ═══ 第三档 A：生产代码零引用（主口径），退役与否随 #209 重建定夺 ═══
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
              "（backend/commands/orders/_invoice.py 的红字过账）"),
    _zero_ref("PurchaseReturn.total_with_tax_l1",
              "同上，与 return_date_l1 成对"),
    _zero_ref("SaleReturn.return_date_l1",
              "销售退货单这两列在生产代码里连字符串引用都没有；退货实际走红字发票链"),
    _zero_ref("SaleReturn.total_with_tax_l1",
              "同上，与 return_date_l1 成对"),

    # ═══ 第三档 B：同名字段借用引用（绑模型口径零引用）═══
    # 主口径里 quantity_l1 这类名字在 InvoiceItem/PurchaseItem 等兄弟表上被访问，
    # 替这几列「作了证」；绑模型口径下它们零引用，且 PurchaseEstimateItem /
    # SaleReturnItem 两表全仓没有创建入口，行根本不可能存在——与第三档 A 同判：
    # 退役与否随 #209 重建定夺。
    _borrowed_ref("PurchaseEstimateItem.quantity_l1",
                  "暂估明细表无创建入口（全仓无 PurchaseEstimateItem 构造点），行不可能存在"),
    _borrowed_ref("PurchaseEstimateItem.unit_price_l1",
                  "同上，暂估明细表整表无写入方"),
    _borrowed_ref("PurchaseEstimateItem.total_price_l1",
                  "同上，暂估明细表整表无写入方"),
    _borrowed_ref("SaleReturnItem.quantity_l1",
                  "销售退货明细表无创建入口（全仓无 SaleReturnItem 构造点），退货走红字发票链"),
    _borrowed_ref("SaleReturnItem.unit_price_l1",
                  "同上，退货明细表整表无写入方"),
    _borrowed_ref("SaleReturnItem.tax_rate_l1",
                  "同上，退货明细表整表无写入方"),
    _borrowed_ref("SaleReturnItem.total_price_l1",
                  "同上，退货明细表整表无写入方"),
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

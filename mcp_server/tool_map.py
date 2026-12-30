"""工具地图 —— 面向助手的定位图。

所有工具一次全给，说明书写在每个工具自己身上，但没有一份东西说
「这些工具按什么顺序用、走到岔路口该看哪一条」。这份地图补的就是这个。

两层结构：

- 本文件上半部分是**手写的判断层**：动线、分岔判据、接入口、状态语义、已知缺口。
- 文末附录 `TOOL_INVENTORY` 是**生成的清单层**（`mcp_server/tool_map_index.py`，
  由 `scripts/generate_tool_map.py` 生成，不手改）：全量工具按动线归组。

读者只有助手。所以这里写的是判断，不是参数表；参数、合法值、返回结构以运行时
契约为准，冲突时以契约为准并把冲突报出来。
"""
from __future__ import annotations

__all__ = ["FLOWS", "PROSE", "render"]

# 流程归属：一条业务动线一个组，组序就是做事顺序。
# 清单层按这个分组渲染；每个工具必须恰好出现在一个组里（生成时断言），
# 工具名写错也会当场报错。新增工具忘了归组，生成器和测试都会拦下来。
FLOWS: list[tuple[str, str, list[str]]] = [
    ("开工：上下文与合法值", "每次会话开头都要走，不是业务动作", [
        "get_tool_map", "get_connection_context", "set_current_account", "get_ui_context",
        "get_enums", "get_recording_status", "get_pending_confirmations", "list_recent_operations",
    ]),
    ("主档：商品、往来单位、银行账户、项目", "业务发生前先把主档建对", [
        "setup_basic_data",
        "add_product", "update_product", "delete_product", "list_products",
        "add_customer", "update_customer", "delete_customer", "list_customers",
        "add_supplier", "update_supplier", "delete_supplier", "list_suppliers",
        "add_bank_account", "list_bank_accounts",
    ]),
    ("发票入账主线：原件 → 收件箱 → 预演 → 入账", "手上有原件时的主路径", [
        "upload_invoice_intake", "extract_invoice_intake", "get_invoice_intake",
        "update_invoice_intake", "delete_invoice_intake", "list_invoice_intakes",
        "get_intake_business", "save_intake_business_facts",
        "preview_intake_business", "execute_intake_business",
    ]),
    ("单据录入快捷路径：票面齐了直接建单", "口头信息齐、不必走收件箱时", [
        "create_purchase_order_with_invoice", "create_sale_order_with_invoice",
        "create_no_invoice_purchase", "create_no_invoice_sale",
        "create_no_invoice_sale_with_receipt",
        "cancel_purchase_order", "return_purchase_order",
        "cancel_sale_order", "return_sale_order",
        "get_purchase_order", "get_sale_order",
        "list_purchase_orders", "list_sale_orders",
    ]),
    ("发票本体：查、认证、红冲", "发票已是正式记录之后的动作", [
        "list_invoices", "certify_invoice", "reverse_invoice",
    ]),
    ("费用：一次性与周期费用", "费用发生、漏录提示、红冲", [
        "create_expense", "update_expense", "delete_expense", "reverse_expense",
        "list_expenses", "create_recurring_expense_plan", "list_recurring_expense_plans",
        "list_recurring_expense_gaps", "decide_recurring_expense_period",
    ]),
    ("结算：收款、付款、往来余额、应收核销", "钱进钱出与往来对账", [
        "create_receipt", "reverse_receipt", "list_receipts",
        "create_payment", "reverse_payment", "list_payments",
        "get_partner_direct_bank_period", "list_partner_balances", "apply_receivable_reconciliation",
        "revert_receivable_reconciliation", "list_journal_entries",
    ]),
    ("垫付与个人往来", "公司欠老板/员工的钱，以及老板私账", [
        "create_personal_advance", "repay_personal_advance", "reverse_personal_advance",
        "reverse_personal_advance_repayment", "list_personal_advances",
        "list_unallocated_repayments", "create_unallocated_repayment",
        "reverse_unallocated_repayment", "allocate_repayment",
        "reverse_repayment_allocation", "create_personal_txn", "update_personal_txn",
        "delete_personal_txn", "list_personal_transactions",
    ]),
    ("银行流水与手工现金历史", "银行流水按回单登记和定性；手工现金新建和编辑未开放，只查历史，不转记银行", [
        "create_bank_entry", "create_bank_transaction", "recognize_bank_transaction",
        "reverse_bank_transaction", "list_bank_transactions",
        "create_cash_flow", "reverse_cash_flow", "list_cash_transactions",
    ]),
    ("资产与存货：固定资产、折旧、盘点、期初", "卡片、折旧、盘盈盘亏与账套起点", [
        "create_fixed_asset", "update_fixed_asset", "depreciate_fixed_asset",
        "batch_depreciate", "dispose_fixed_asset", "list_fixed_assets",
        "adjust_inventory", "get_inventory_adjustment", "approve_inventory_adjustment", "reverse_inventory_adjustment", "list_inventory_balances",
        "create_opening_balance", "bind_opening_bank_allocations",
    ]),
    ("项目成本：领用、归集、人工确认、结转", "项目主档与完工结转", [
        "create_project", "update_project", "list_projects",
        "create_project_issue", "create_project_cost_entry", "confirm_project_labor",
        "transfer_project_cost", "reverse_project_transfer", "list_collectable_advances",
    ]),
    ("期末：月结、税务申报与核对", "一个期间的收口", [
        "month_end_close", "get_tax_declaration_versions", "declare_vat", "declare_surcharge", "declare_income_tax",
        "check_tax", "switch_taxpayer_type", "record_historical_tax_evidence",
        "add_qualification_fact", "update_qualification_fact", "delete_qualification_fact",
    ]),
    ("报表：取数、固版、填报、说明、追溯", "报表从生成到说明的整条链", [
        "read_accounting_resource",
        "get_balance_sheet", "get_income_statement", "get_financial_report",
        "save_report_version", "get_report_version", "preview_report_version_export",
        "export_report_version", "attach_report_evidence", "review_report_evidence",
        "declare_report_submission", "list_report_warnings", "get_report_fill_list",
        "decide_report_warning", "save_report_baseline", "save_explanation_draft",
        "confirm_explanation_draft", "get_business_todos", "save_todo_decision",
        "get_number_trace",
    ]),
    ("准则与撤销", "查口径，以及撤掉刚录错的一笔", [
        "search_knowledge_rules", "get_knowledge_rule", "get_knowledge_coverage",
        "undo_last_operation",
    ]),
]


PROSE = """\
# 工具地图

这是**定位用的地图**，不是手册：每处只给「这一步做什么、凭什么分岔」。参数、合法值、
返回结构以运行时契约为准；业务口径以 `finance-agent` 技能下的手册为准。两边冲突时以
契约为准，并把冲突报出来。

什么时候看它：不知道该用哪个工具、不确定能不能跳过某一步、刚被拒绝不知道下一跳、
按工具名猜不出该归哪一步。已知的用法就不必看。

## 主流程：一张单据从手上到账上

### 1. 开工：先证明在跟谁说话

`get_connection_context` 读实例与账本清单 → 涉及哪本账先 `set_current_account`。用户说
「这个月」「这张报表」时先 `get_ui_context`，读不到才问。**不要默认用第一本账。**

### 2. 主档不够就先建

商品、客户、供应商、银行账户缺了，业务做不下去。单个建用 `add_*`，批量铺底用
`setup_basic_data`。改之前先用 `list_*` 查到真实编号——主档的 id 是后面所有单据的入口。

### 3. 分岔：手上有没有发票原件？

- **有原件**（PDF/图片）→ 走收件主线：
  `upload_invoice_intake` 生成草稿 →（扫描件）`extract_invoice_intake` 只存候选 →
  `get_invoice_intake` 看草稿与候选 → `update_invoice_intake` 补齐票面 →
  `get_intake_business` 读已确认事实与真正缺失项 → `save_intake_business_facts` 存用户确认的
  事实 → `preview_intake_business` 预演 → 用户看过预演后 `execute_intake_business` 入账。
  草稿是过程物：重复上传、认错票面、用户改主意，用 `delete_invoice_intake` 清掉（只删待补全的）。
- **有票采购、个人垫付** → 不走快捷。先查发票及收件，已登记的不重复，已有原件沿用；
  没有原件请用户提供。核实采购日、实际垫付人和垫付日，只问缺项，不改作公司付款。
- **其它没有原件、票面和事实都已问清** → 走快捷路径：`create_purchase_order_with_invoice` /
  `create_sale_order_with_invoice`，一次调用完成登记与入账，可先 `dry_run` 预演。这两条是
  原子的：入账被拒时草稿跟着回滚，明确被拒后先修正输入。若回执丢失，先查单，不盲目重录。
- **根本没有票**（个体户、小规模常见）→ `create_no_invoice_purchase` /
  `create_no_invoice_sale`：按实际成交金额入账，不生成发票、不产生进项税。

两条路走同一套入账规则。上传、补票面、存事实、预演**都不入账**。

### 4. 分岔：这张票要不要顺带建单？

发票能驱动库存。但补票、货已在别处入过库的情况，自动建单会重复增加库存——**建不建单要问
用户**，不要默认。

### 5. 分岔：钱怎么走的？

- 客户付了钱：先用当前账本核对原单、已收记录和实际到账账户。确认是**新无票销售且一笔全额到账一个公司账户**
  → `create_no_invoice_sale_with_receipt`，只一次软件确认；**已有单**且明确实际公司账户 → `create_receipt` 核销原单。
  归属不明先核实，剩下的关键事实集中问一次；个人代收不是个人垫付（private_advance），没有安全入口时说明本次未登记，
  不转写成公司收款。收款记错才用 `reverse_receipt` 按原日整笔冲销，不用于记录实际退款。
- 付给供应商、发工资、缴税 → `create_payment`。新公司银行付款必须明确本账本实际扣款账户，不猜首户或现金；
  个人垫付明确实际垫付人、不填公司银行，已随付款登记的垫付不另记。结果不明先核对原付款、冲红和流水，
  不为同一笔更正或重试换业务键。
- 老板或员工先垫了 → `create_personal_advance`；新还款明确本账本实际出款银行再走 `repay_personal_advance`。
  手工现金未开放，不默认银行；同一笔沿用原请求号，结果不清楚先查不重记。已有银行支出要分给多张垫付单，
  先核对原流水与现有偿还，再用 `create_unallocated_repayment` 和 `allocate_repayment` 归属已有款项。
- 真实银行进出：核对当前账本的实际账户和银行回单，先用 `list_bank_transactions` 查是否已登记；
  未登记的银行流水用 `create_bank_transaction`。已有流水只缺利息、手续费定性时用
  `recognize_bank_transaction`，不要再建一条；已核实没有原流水且要新增利息或手续费时用 `create_bank_entry`。
- 手工纸币不是银行流水：手工现金新建和编辑未开放，只用 `list_cash_transactions` 查历史。
  本次不记账，不自动改到银行或用其他业务入口补记。

### 6. 期末：一个期间怎么收口

`month_end_close` 月结 → `declare_vat` / `declare_surcharge` / `declare_income_tax` 申报 →
`check_tax` 核对系统金额与外部金额的差额。申报前必须先月结，否则税额没汇总。
切换纳税人身份须通过 `switch_taxpayer_type` 提供用户确认的实际日级生效日与真实 `basis`（如主管机关登记通知）；
已报/已结属期不得倒改，原依据不明则停下核对，未选账本的参数预演不等于历史校验。

### 7. 报表：从取数到说明

`get_balance_sheet` / `get_income_statement` / `get_financial_report` 取数（带追溯链）→
`save_report_version` 固版（固版后旧版本只作对照，不回写本期）→ `preview_report_version_export`
预检指纹 → `export_report_version` 导出 → `attach_report_evidence` 挂原件、
`review_report_evidence` 追加核对 → `declare_report_submission` 记录「已报送」。

固版每次正式保存新增版本。回执不明先核对已存版本，不重复保存：已知编号用
`get_report_version`；没有编号，用同账同属期的 `get_report_fill_list` 取得
`compare_version_id`，只当最近版本线索，再核对口径，不能断言是刚才那次。
无法确认时请核对网页版本列表；只在用户明确另存时再保存。

报送、缴款、入账、归档是四个独立状态，由证据或账内未冲红凭证推导，**不能靠工具置位**。
导出不等于申报成功。

## 接入口：用户不是从头开始

- **「这笔录错了」** → 先分清阶段：刚录、还没入账，用 `list_recent_operations` 找到它，
  `undo_last_operation` 只定位预演；已是草稿，用对应的 `delete_*`，收件草稿用 `update_invoice_intake`
  更正；已经入账，只能红冲（`reverse_expense` / `reverse_payment` / `reverse_receipt` /
  `reverse_invoice` …），已入账数据不改不删。`list_recent_operations` 无筛选时按真实提交日志列出所有域，未知来源不允许快捷冲红；`undo_last_operation` 先预演定位，核对类型、金额、日期和编号，按 next_action
  指定的单号发起冲红，候选不唯一先问用户。发票用 `reverse_invoice`，须有独立录入的红字发票和原因。
  不自动跳到更早一笔。
- **「账对不上」** → 核实账本、对象和期间；同名用原单区分。指定客户或供应商的期间往来先用
  `get_partner_direct_bank_period`，只报可核实的银行收付及逐笔确认的客户拆分。待核不报零；改口按新截止日重查，
  不以今天的结清状态回答上月余额。旧列表 `list_partner_balances` 仅供定位，查不到不代表结清。
  多户未逐一核清，不用已核小计当完整汇总。凭证看
  `list_journal_entries`；报表某个数哪来的看 `get_number_trace`；应收核销用
  `apply_receivable_reconciliation`，撤核销用 `revert_receivable_reconciliation`。
- **「这张票哪去了」** → `list_invoice_intakes` 看收件箱、`list_invoices` 看正式发票；
  两者之间就是「没入账」的那一段。
- **「该收的钱收了吗」** → 查 `get_sale_order`、`list_receipts` 和 `list_bank_transactions`，
  按原单和来源编号核对，不能仅凭同额推断。遇多单分配还须核对核销记录；证据不足先待核。
- **「哪些还没做」** → `get_business_todos`、`list_recurring_expense_gaps`、
  `list_report_warnings`。

## 底层词汇层：每次都要用，但不是业务动作

- `read_accounting_resource`：按 URI 读增值税政策快照/适用判断、报表追溯链与会计科目表。
  引导词里的 accounting:// 资源都从这里读；URI 按资源模板填齐参数，缺参数会被拒绝。
- `get_enums`：全部合法值与中文标签，与网页下拉同源。用户的说法不在清单里，把清单给用户
  挑，不要自己选一个最像的。
- `list_*`：改之前查真实编号。**不要凭记忆填 id**——填错就是一条查不到来源的记录。
- 清单返回 has_more=true 时，保持筛选条件，把 next_offset 传给 offset 续查。个人流水合计覆盖所有页，只取一次。
- 费用首次录入保留唯一请求号。中断后重新选择原账本，用 `get_recording_status` 按费用请求号、
  票号或收件编号核对。已入账或已冲红不重录，草稿只补缺项，预演失效要重做，执行仍须用户确认。
  未查到或匹配多条时先人工核对。待批准的冲红另查 `get_pending_confirmations`。
- 费用重试沿用原 request_id，回执标记 replayed 表示取回原单，不能说成新建成功。
- `get_pending_confirmations`：不可逆操作被确认闸拦下后落在界面等人点。`approved=false`
  继续等，`true` 也只说明已批准；原意未变、账本和事实一致才带 `confirm_token` 重试原工具（30 分钟内有效）。
  改口或暂缓先停；旧卡未批请用户点该卡“取消”，已批或结果不明先查原单。同一笔改口不换键，不用旧令牌。
- `search_knowledge_rules` / `get_knowledge_rule` / `get_knowledge_coverage`：查税务与会计
  口径的出处，不拿记忆当准则。

## 每步的状态语义

若预演返回 preview_scope=parameters_only，只展示输入与预计影响，不能声称业务校验已通过。
preview_scope=posting 表示按当时数据执行入账校验并回滚，正式写入时仍会重验。
order_status=suspended 表示订单挂起，到期需用户确认，不得宣称已出入库或已生成凭证。

| 状态 | 从哪看出来 | 能怎么说 |
|---|---|---|
| 预演 | 返回 `dry_run=true` | 「预演过了，还没写库」 |
| 草稿 | 草稿工具返回 id，没有凭证 | 「草稿，未入账」 |
| 待确认 | `pending_confirmation` + `confirm_token` | 「待用户在界面确认，尚未执行」 |
| 已入账 | 有单据号与凭证号 | 「已入账」 |

## 这张图没覆盖的地方

1. **银行对账本身没有工具**：网页有对账入口，助手侧只能登记流水、确认性质。用户要对账，
   说明缺口，不要拿别的工具凑。
2. **收付款账户**：先核实本账本实际收付账户，不用第一个账户或唯一候选代替事实。只问还不能核实的账户，
   不把私人微信代收记成公司进账，也不为不明收付另造手工流水。
3. **工具全量常驻**：所有工具一次全给，选择成本在这一侧——先按上面的动线定位，再到附录里
   找具体工具名，不要在契约列表里从头翻。
4. **没有专门的「查历史某笔」全文检索**：靠对应的 `list_*` 加日期窗口，窗口不给就等于
   全表扫。

## 该读哪个手册

手册在 `finance-agent` 技能的 `references/` 下。技能没加载、或读不到文件时，按上面动线
办事并以运行时契约为准，不要编造手册里可能有的口径。

| 用户在办的事 | 手册 |
|---|---|
| 费用、周期费用 | `expense.md` |
| 采购、销售、无票、退货 | `purchase-sales.md` |
| 发票录入、认证、红冲 | `invoice.md` |
| 付款、收款、银行流水、个人垫付 | `settlement.md` |
| 固定资产、库存、期初、个人流水、项目成本 | `asset-inventory.md` |
| 月结、税务、报表与金额追溯 | `period-tax.md` |
"""


def render() -> str:
    """地图全文 = 手写判断层 + 生成的清单层附录。

    附录延迟导入：手写层不依赖生成层，生成脚本才能先读 FLOWS 再写清单，
    两边不会有导入环。
    """
    from .tool_map_index import TOOL_INVENTORY

    return PROSE.rstrip() + "\n\n" + TOOL_INVENTORY

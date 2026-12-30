"""工具清单（生成文件，不要手改）。

由 `python scripts/generate_tool_map.py` 从 `mcp_server.tools` 的运行时契约与
`mcp_server.tool_map.FLOWS` 生成。工具增删、改名或换归组之后必须重新生成；
`--check` 与 `tests/unit/test_tool_map.py` 都会比对落盘内容与代码是否一致。

正文在 `mcp_server/tool_map.py`，这里只是它的附录。
"""
from __future__ import annotations

TOOL_COUNT = 148
WRITE_COUNT = 94

TOOL_INVENTORY = """\
## 全量工具按动线归组

共 148 个工具：写 94 / 读 54。这里只给名字和归组——按顺序看，同一步该用哪几个就在一起。参数、合法值、返回结构以运行时契约为准，不在这张图上。

**开工：上下文与合法值**（8）

每次会话开头都要走，不是业务动作。

`get_tool_map` · `get_connection_context` · `set_current_account` · `get_ui_context`
`get_enums` · `get_recording_status` · `get_pending_confirmations`
`list_recent_operations`

**主档：商品、往来单位、银行账户、项目**（15）

业务发生前先把主档建对。

`setup_basic_data` · `add_product` · `update_product` · `delete_product` · `list_products`
`add_customer` · `update_customer` · `delete_customer` · `list_customers` · `add_supplier`
`update_supplier` · `delete_supplier` · `list_suppliers` · `add_bank_account`
`list_bank_accounts`

**发票入账主线：原件 → 收件箱 → 预演 → 入账**（10）

手上有原件时的主路径。

`upload_invoice_intake` · `extract_invoice_intake` · `get_invoice_intake`
`update_invoice_intake` · `delete_invoice_intake` · `list_invoice_intakes`
`get_intake_business` · `save_intake_business_facts` · `preview_intake_business`
`execute_intake_business`

**单据录入快捷路径：票面齐了直接建单**（13）

口头信息齐、不必走收件箱时。

`create_purchase_order_with_invoice` · `create_sale_order_with_invoice`
`create_no_invoice_purchase` · `create_no_invoice_sale`
`create_no_invoice_sale_with_receipt` · `cancel_purchase_order` · `return_purchase_order`
`cancel_sale_order` · `return_sale_order` · `get_purchase_order` · `get_sale_order`
`list_purchase_orders` · `list_sale_orders`

**发票本体：查、认证、红冲**（3）

发票已是正式记录之后的动作。

`list_invoices` · `certify_invoice` · `reverse_invoice`

**费用：一次性与周期费用**（9）

费用发生、漏录提示、红冲。

`create_expense` · `update_expense` · `delete_expense` · `reverse_expense` · `list_expenses`
`create_recurring_expense_plan` · `list_recurring_expense_plans`
`list_recurring_expense_gaps` · `decide_recurring_expense_period`

**结算：收款、付款、往来余额、应收核销**（11）

钱进钱出与往来对账。

`create_receipt` · `reverse_receipt` · `list_receipts` · `create_payment`
`reverse_payment` · `list_payments` · `get_partner_direct_bank_period`
`list_partner_balances` · `apply_receivable_reconciliation`
`revert_receivable_reconciliation` · `list_journal_entries`

**垫付与个人往来**（14）

公司欠老板/员工的钱，以及老板私账。

`create_personal_advance` · `repay_personal_advance` · `reverse_personal_advance`
`reverse_personal_advance_repayment` · `list_personal_advances`
`list_unallocated_repayments` · `create_unallocated_repayment`
`reverse_unallocated_repayment` · `allocate_repayment` · `reverse_repayment_allocation`
`create_personal_txn` · `update_personal_txn` · `delete_personal_txn`
`list_personal_transactions`

**银行流水与手工现金历史**（8）

银行流水按回单登记和定性；手工现金新建和编辑未开放，只查历史，不转记银行。

`create_bank_entry` · `create_bank_transaction` · `recognize_bank_transaction`
`reverse_bank_transaction` · `list_bank_transactions` · `create_cash_flow`
`reverse_cash_flow` · `list_cash_transactions`

**资产与存货：固定资产、折旧、盘点、期初**（13）

卡片、折旧、盘盈盘亏与账套起点。

`create_fixed_asset` · `update_fixed_asset` · `depreciate_fixed_asset` · `batch_depreciate`
`dispose_fixed_asset` · `list_fixed_assets` · `adjust_inventory`
`get_inventory_adjustment` · `approve_inventory_adjustment` · `reverse_inventory_adjustment`
`list_inventory_balances` · `create_opening_balance` · `bind_opening_bank_allocations`

**项目成本：领用、归集、人工确认、结转**（9）

项目主档与完工结转。

`create_project` · `update_project` · `list_projects` · `create_project_issue`
`create_project_cost_entry` · `confirm_project_labor` · `transfer_project_cost`
`reverse_project_transfer` · `list_collectable_advances`

**期末：月结、税务申报与核对**（11）

一个期间的收口。

`month_end_close` · `get_tax_declaration_versions` · `declare_vat` · `declare_surcharge`
`declare_income_tax` · `check_tax` · `switch_taxpayer_type`
`record_historical_tax_evidence` · `add_qualification_fact` · `update_qualification_fact`
`delete_qualification_fact`

**报表：取数、固版、填报、说明、追溯**（20）

报表从生成到说明的整条链。

`read_accounting_resource` · `get_balance_sheet` · `get_income_statement`
`get_financial_report` · `save_report_version` · `get_report_version`
`preview_report_version_export` · `export_report_version` · `attach_report_evidence`
`review_report_evidence` · `declare_report_submission` · `list_report_warnings`
`get_report_fill_list` · `decide_report_warning` · `save_report_baseline`
`save_explanation_draft` · `confirm_explanation_draft` · `get_business_todos`
`save_todo_decision` · `get_number_trace`

**准则与撤销**（4）

查口径，以及撤掉刚录错的一笔。

`search_knowledge_rules` · `get_knowledge_rule` · `get_knowledge_coverage`
`undo_last_operation`
"""

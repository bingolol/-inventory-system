"""存量写命令的契约迁移基线——只减不增。

三张清单，都是「尚未迁移」的白名单；`commands.contract.assert_declared` 在注册期
与派发期都会查它们，`tests/invariants/test_command_contract_378.py` 把住棘轮：

- `LEGACY_COMMANDS`：完全没有声明单的命令（连 validation/audit 豁免都没写）。
- `VALIDATION_IN_HANDLER`：已交声明单、但校验仍留在 handler 或它调用的领域服务里，
  未拆成声明单上的有序步骤。
- `AUDIT_IN_HANDLER`：已交声明单、但审计仍在 handler 内直写 `log_op`。

三张清单都只能减：给命令补上对应声明后删条目；反向操作（把已迁移的命令加回清单）
会让 `test_command_contract_378.py` 立刻红。新命令一条都进不来——它必须自己交
声明单，没有豁免可写。
"""

from __future__ import annotations

LEGACY_COMMANDS: frozenset[str] = frozenset({
    "AdjustInventory",
    "AllocateRepayment",
    "ApplyReceiptReconciliation",
    "ApproveInventoryAdjustment",
    "ArchiveReportExplanation",
    "AttachReportEvidence",
    "BatchDepreciateFixedAssets",
    "BindReportAnchor",
    "CancelOrder",
    "CertifyInvoice",
    "ConfirmBankReconciliation",
    "ConfirmProjectLaborEngagement",
    "ConfirmReportExplanation",
    "ConfirmSuspendedOrder",
    "ConvertTaxPaymentRegistration",
    "CorrectTaxPaymentRegistration",
    "CreateBankAccount",
    "CreateBankEntry",
    "CreateCashFlowTransaction",
    "CreateFixedAssetWithJournal",
    "CreateInvoiceIntake",
    "CreateOpeningBalance",
    "CreateOrder",
    "CreatePartner",
    "CreatePersonalAdvance",
    "CreateProduct",
    "CreateProject",
    "CreateReportBaseline",
    "CreateReportExplanation",
    "CreateUnallocatedRepayment",
    "DecideReportWarning",
    "DeclareIncomeTax",
    "DeclareReportSubmissionCommand",
    "DeclareSurcharge",
    "DeclareVAT",
    "DeleteBankAccount",
    "DeleteCashFlowTransaction",
    "DeleteExpense",
    "DeleteInvoiceIntake",
    "DeleteOrder",
    "DeletePartner",
    "DeleteProduct",
    "DepreciateFixedAsset",
    "DisposeFixedAsset",
    "ExecuteIntakeBusiness",
    "ExportSavedReport",
    "ExtractInvoiceIntake",
    "ForceMatchBankReconciliation",
    "GenerateReconciliationEntry",
    "ImportBankStatement",
    "ImportReportWarnings",
    "MarkRecurringPlanPeriod",
    "MonthEndClose",
    "PostInvoiceIntake",
    "PreviewIntakeBusiness",
    "RecognizeBankTransaction",
    "ReconcileBank",
    "RecordBusinessFact",
    "RecordHistoricalTaxEvidence",
    "RecordReportArchive",
    "RefreshReportPrecheck",
    "RestoreOrder",
    "ReturnOrder",
    "ReverseAssetDisposal",
    "ReverseBankTransaction",
    "ReverseCashFlowTransaction",
    "ReverseDepreciation",
    "ReverseExpense",
    "ReverseInventoryAdjustment",
    "ReverseInvoice",
    "ReverseJournal",
    "ReversePayment",
    "ReversePersonalAdvance",
    "ReversePersonalAdvanceRepayment",
    "ReverseReceipt",
    "ReverseRepaymentAllocation",
    "ReverseUnallocatedRepayment",
    "RevertReceiptReconciliation",
    "ReviewReportEvidenceCommand",
    "SaveIntakeBusinessFacts",
    "SaveReportVersion",
    "SaveTodoDecision",
    "UnlinkRecurringPlanPeriod",
    "UpdateAssetWithInvoice",
    "UpdateBankAccount",
    "UpdateCashFlowTransaction",
    "UpdateExpense",
    "UpdateIntakeNotes",
    "UpdateInvoice",
    "UpdateInvoiceIntake",
    "UpdateOrderFields",
    "UpdateOrderItems",
    "UpdatePartner",
    "UpdateProduct",
    "UpdateReportExplanation",
})

# 校验仍在 handler / 领域服务内的命令：这些命令的入参校验本来就只有一个实现
# （services.expense_entry、recurring_expense_commands.create_plan 之类），
# dispatch 再调一次会重复执行查询与判定。迁移方向是把那段唯一实现提成声明单上的
# 具名步骤；在此之前豁免理由必须点名实现所在。
VALIDATION_IN_HANDLER: frozenset[str] = frozenset({
    "CreateBankTransaction",
    "CreateExpense",
    "CreateInvoice",
    "CreateInvoiceWithFixedAsset",
    "CreateNoInvoicePurchase",
    "CreateNoInvoiceSale",
    "CreatePayment",
    "CreateProjectCostEntry",
    "CreateProjectIssue",
    "CreateReceipt",
    "CreateRecurringPlan",
    "LinkRecurringPlanExpense",
    "RegisterTaxPayment",
    "RepayPersonalAdvance",
    "ReverseProjectCostTransfer",
    "TransferProjectCost",
})

# 审计仍在 handler 内直写 log_op、或因故不落 OperationLog 的命令：本批只立契约与
# 幂等，不改 95 处日志文案。建账命令属后一类（账本自身尚不存在，没有可挂的账本外键）。
AUDIT_IN_HANDLER: frozenset[str] = frozenset({
    "CreateAccount",
    "CreateBankTransaction",
    "CreateExpense",
    "CreateInvoice",
    "CreateInvoiceWithFixedAsset",
    "CreateNoInvoicePurchase",
    "CreateNoInvoiceSale",
    "CreatePayment",
    "CreateProjectCostEntry",
    "CreateProjectIssue",
    "CreateReceipt",
    "CreateRecurringPlan",
    "LinkRecurringPlanExpense",
    "RegisterTaxPayment",
    "RepayPersonalAdvance",
    "ReverseProjectCostTransfer",
    "TransferProjectCost",
})

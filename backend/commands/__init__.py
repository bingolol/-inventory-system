"""commands — 命令模式包"""

from .base import Command, CommandHandler, register, dispatch, dispatch_safe, get_registered_commands

# 导入各命令模块以触发 @register 装饰器注册
from . import orders  # noqa: F401
from . import attempt_commands  # noqa: F401
from . import account_authority_commands  # noqa: F401
from . import account_commands  # noqa: F401  建账命令（lineage 与测试直接引用，同属注册表）
from . import finance_commands  # noqa: F401
from . import product_commands  # noqa: F401
from . import partner_commands  # noqa: F401
from . import personal_commands  # noqa: F401
from . import month_end  # noqa: F401
from . import bank_reconcile  # noqa: F401
from . import cash_commands  # noqa: F401
from . import personal_advance_commands  # noqa: F401
from . import bank_master_commands, bank_transaction_commands, bank_classification_commands  # noqa: F401
from . import fixed_asset_commands  # noqa: F401
from . import taxpayer_commands  # noqa: F401
from . import qualification_commands  # noqa: F401
from . import intake_commands  # noqa: F401
from .intake_business_commands import SaveIntakeBusinessFacts, PreviewIntakeBusiness, ExecuteIntakeBusiness
from .business_fact_commands import RecordBusinessFact
from .tax_evidence_commands import RecordHistoricalTaxEvidence

# 从子模块导出具体命令类
from .product_commands import (
    CreateProduct,
    UpdateProduct,
    DeleteProduct,
    AdjustInventory,
    ApproveInventoryAdjustment,
    ReverseInventoryAdjustment,
)
from .partner_commands import (
    CreatePartner,
    UpdatePartner,
    DeletePartner,
)
from .personal_commands import (
    CreatePersonalTransaction,
    UpdatePersonalTransaction,
    DeletePersonalTransaction,
)
from .month_end import (
    MonthEndClose,
    ReopenPeriod,
)
from .bank_reconcile import (
    ImportBankStatement,
    ReconcileBank,
    ForceMatchBankReconciliation,
    ConfirmBankReconciliation,
    ConfirmReconciliationFee,
)
from .expense_commands import CreateExpense, UpdateExpense, ReverseExpense, DeleteExpense
from .payment_commands import CreatePayment, ReversePayment
from .receipt_commands import CreateReceipt, ReverseReceipt
from . import receivable_reconciliation_commands  # noqa: F401
from .receivable_reconciliation_commands import (
    ApplyReceiptReconciliation,
    RevertReceiptReconciliation,
)
from .personal_advance_commands import (
    AllocateRepayment,
    CreatePersonalAdvance,
    RepayPersonalAdvance,
    ReversePersonalAdvance,
    ReversePersonalAdvanceRepayment,
    ReverseRepaymentAllocation,
)
from .bank_master_commands import CreateBankAccount, UpdateBankAccount, DeleteBankAccount
from .bank_transaction_commands import CreateBankTransaction, CreateBankEntry
from .fixed_asset_commands import (
    DepreciateFixedAsset,
    BatchDepreciateFixedAssets,
    DisposeFixedAsset,
)
from .qualification_commands import (
    CreateQualificationFact,
    UpdateQualificationFact,
    DeleteQualificationFact,
)
from .orders import (
    CreateOrder,
    CancelOrder,
    ReturnOrder,
    DeleteOrder,
    UpdateOrderItems,
    UpdateOrderFields,
    RestoreOrder,
    CreateInvoice,
    UpdateInvoice,
    CertifyInvoice,
    CreateInvoiceWithFixedAsset,
    ReverseInvoice,
    UpdateAssetWithInvoice,
)
from .intake_commands import (
    ExtractInvoiceIntake,
    CreateInvoiceIntake,
    UpdateInvoiceIntake,
    PostInvoiceIntake,
)

__all__ = [
    "Command",
    "CommandHandler",
    "register",
    "dispatch",
    "dispatch_safe",
    "get_registered_commands",
    # Product commands
    "CreateProduct",
    "UpdateProduct",
    "DeleteProduct",
    "AdjustInventory",
    "ApproveInventoryAdjustment",
    "ReverseInventoryAdjustment",
    # Partner commands
    "CreatePartner",
    "UpdatePartner",
    "DeletePartner",
    # Personal transaction commands
    "CreatePersonalTransaction",
    "UpdatePersonalTransaction",
    "DeletePersonalTransaction",
    # Finance commands
    "CreateOpeningBalance",
    # Month-end close
    "MonthEndClose",
    "ReopenPeriod",
    # Bank reconciliation
    "ImportBankStatement",
    "ReconcileBank",
    "ForceMatchBankReconciliation",
    "ConfirmBankReconciliation",
    "ConfirmReconciliationFee",
    # Cash commands
    "CreateExpense",
    "UpdateExpense",
    "ReverseExpense",
    "DeleteExpense",
    "CreatePayment",
    "ReversePayment",
    "CreateReceipt",
    "ReverseReceipt",
    # Personal advance commands
    "AllocateRepayment",
    "CreatePersonalAdvance",
    "RepayPersonalAdvance",
    "ReversePersonalAdvance",
    "ReversePersonalAdvanceRepayment",
    "ReverseRepaymentAllocation",
    # Bank commands
    "CreateBankAccount",
    "UpdateBankAccount",
    "DeleteBankAccount",
    "CreateBankTransaction",
    "CreateBankEntry",
    # Fixed asset commands
    "DepreciateFixedAsset",
    "BatchDepreciateFixedAssets",
    "DisposeFixedAsset",
    # Qualification fact commands
    "CreateQualificationFact",
    "UpdateQualificationFact",
    "DeleteQualificationFact",
    # Order commands (parameterized)
    "CreateOrder",
    "CancelOrder",
    "ReturnOrder",
    "DeleteOrder",
    "UpdateOrderItems",
    "UpdateOrderFields",
    "RestoreOrder",
    # Invoice commands
    "CreateInvoice",
    "UpdateInvoice",
    "CertifyInvoice",
    "CreateInvoiceWithFixedAsset",
    "ReverseInvoice",
    "UpdateAssetWithInvoice",
    # Intake commands
    "ExtractInvoiceIntake",
    "CreateInvoiceIntake",
    "UpdateInvoiceIntake",
    "PostInvoiceIntake",
    "SaveIntakeBusinessFacts", "PreviewIntakeBusiness", "ExecuteIntakeBusiness",
    # 事实与证据录入
    "RecordBusinessFact", "RecordHistoricalTaxEvidence",
    # 银行往来函证复核
    "ApplyReceiptReconciliation", "RevertReceiptReconciliation",
]

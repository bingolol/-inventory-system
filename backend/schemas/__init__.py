# schemas 包统一导出
# 所有公共 schema 类从此处导出，确保 from schemas import XXX 向后兼容

from .account import (
    AccountOut, AccountUpdate, AccountCreate, TaxpayerIdentityCorrectionCreate, TaxpayerIdentityConfirmCreate,
    TaxpayerIdentityHistoryOut,
)

from .common import (
    ReportOverview, PaginatedResponse, PersonalSummary, OperationResultOut,
)

from .product import ProductBase, ProductCreate, ProductUpdate, ProductOut

from .partner import (
    SupplierBase, SupplierCreate, SupplierUpdate, SupplierOut,
    CustomerBase, CustomerCreate, CustomerUpdate, CustomerOut,
)

from .order import (
    PurchaseItemCreate, PurchaseItemOut,
    PurchaseOrderCreate, PurchaseOrderUpdate, PurchaseOrderOut,
    NoInvoicePurchaseItem, NoInvoicePurchaseCreate,
    NoInvoiceSaleItem, NoInvoiceSaleCreate,
    SaleItemCreate, SaleItemOut,
    SaleOrderCreate, SaleOrderUpdate, SaleOrderOut, SaleOrderEditOut,
    InventoryOut, InventoryAdjust, InventoryApprove,
    ReturnItemCreate, SaleReturnCreate, PurchaseReturnCreate,
    OrderListSummary, SaleOrderListResponse, PurchaseOrderListResponse,
)

from .invoice import (
    InvoiceBase, InvoiceCreate, InvoiceUpdate, InvoiceItemOut, InvoiceOut,
    InvoiceQuickCreate, InvoiceList, InvoiceWithFixedAssetCreate, InvoicePdfUploadResponse,
    FixedAssetBlock, InvoiceListSummary, InvoiceListResponse,
    DeriveAmountsLineInput, DeriveAmountsRequest,
    DeriveAmountsLineResult, DeriveAmountsResponse,
)

from .expense import ExpenseBase, ExpenseCreate, ExpenseUpdate, ExpenseOut, ExpenseListResponse
from .receipt import ReceiptCreate, ReceiptOut, ReceiptListSummary, ReceiptListResponse
from .payment import PaymentCreate, PaymentOut, ExpenseAllocationIn, ExpenseAllocationOut, PaymentListSummary, PaymentListResponse

from .personal import (
    OperationLogOut,
    PersonalTransactionCreate, PersonalTransactionUpdate, PersonalTransactionOut,
)

from .personal_advance import (
    PersonalAdvanceBase, PersonalAdvanceCreate, PersonalAdvanceOut,
    PersonalAdvanceRepaymentCreate, PersonalAdvanceRepaymentOut,
    PersonalAdvanceSummary, RepaymentAllocationCreate, RepaymentAllocationOut,
    UnallocatedRepaymentCreate,
)

from .project import ProjectIssueCreate, ProjectCostEntryCreate

from .finance import (
    OpeningBalanceBase, OpeningBalanceCreate, OpeningBalancePreviewRequest, OpeningBankBindRequest,
    OpeningBalanceUpdate, OpeningBalanceOut,
    OpeningInventoryItem,
    FixedAssetBase, FixedAssetCreate, FixedAssetUpdate, FixedAssetOut,
    FixedAssetWithInvoiceUpdate, FixedAssetListSummary, FixedAssetListResponse, InvoiceDisplaySummary,
    IntangibleAssetBase, IntangibleAssetCreate, IntangibleAssetUpdate, IntangibleAssetOut,
    TaxReport, TaxReportMonth, IncomeTaxReport,
    VATDeclaration, IncomeTaxPrepayment, AssetDepreciationDetail,
    BalanceSheet, IncomeStatement,
    CashFlowTransactionCreate, CashFlowTransactionUpdate, CashFlowTransactionOut,
    CashFlowStatement,
    VATDeclarationCreate, VATDeclarationOut,
    SurchargeDeclarationCreate, SurchargeDeclarationOut,
    DeclaredPeriodOut,
)

from .inventory_adjustment import InventoryAdjustmentCreate, InventoryAdjustmentOut
from .bank import (
    BankAccountCreate,
    BankTransactionCreate, BankTransactionOut, BankTransactionListSummary, BankTransactionListResponse,
)

from .qualification import (
    QualificationFactCreate, QualificationFactUpdate, QualificationFactOut,
    QualificationAssessmentOut, QualificationSourceOut,
)

__all__ = [
    # account
    "AccountOut", "AccountUpdate", "AccountCreate",
    "TaxpayerIdentityCorrectionCreate", "TaxpayerIdentityConfirmCreate", "TaxpayerIdentityHistoryOut",
    # common
    "ReportOverview", "PaginatedResponse", "PersonalSummary", "OperationResultOut",
    # product
    "ProductBase", "ProductCreate", "ProductUpdate", "ProductOut",
    # partner
    "SupplierBase", "SupplierCreate", "SupplierUpdate", "SupplierOut",
    "CustomerBase", "CustomerCreate", "CustomerUpdate", "CustomerOut",
    # order
    "PurchaseItemCreate", "PurchaseItemOut",
    "PurchaseOrderCreate", "PurchaseOrderUpdate", "PurchaseOrderOut",
    "NoInvoicePurchaseItem", "NoInvoicePurchaseCreate",
    "NoInvoiceSaleItem", "NoInvoiceSaleCreate",
    "SaleItemCreate", "SaleItemOut",
    "SaleOrderCreate", "SaleOrderUpdate", "SaleOrderOut", "SaleOrderEditOut",
    "InventoryOut", "InventoryAdjust", "InventoryApprove",
    "ReturnItemCreate", "SaleReturnCreate", "PurchaseReturnCreate",
    "OrderListSummary", "SaleOrderListResponse", "PurchaseOrderListResponse",
    # invoice
    "InvoiceBase", "InvoiceCreate", "InvoiceUpdate", "InvoiceItemOut", "InvoiceOut",
    "InvoiceQuickCreate", "InvoiceList", "InvoiceWithFixedAssetCreate", "InvoicePdfUploadResponse",
    "InvoiceListSummary", "InvoiceListResponse",
    "DeriveAmountsLineInput", "DeriveAmountsRequest",
    "DeriveAmountsLineResult", "DeriveAmountsResponse",
    "FixedAssetBlock",
    # expense
    "ExpenseBase", "ExpenseCreate", "ExpenseUpdate", "ExpenseOut", "ExpenseListResponse",
    "ReceiptCreate", "ReceiptOut", "ReceiptListSummary", "ReceiptListResponse",
    "PaymentCreate", "PaymentOut", "ExpenseAllocationIn", "ExpenseAllocationOut",
    "PaymentListSummary", "PaymentListResponse",
    # personal
    "OperationLogOut",
    "PersonalTransactionCreate", "PersonalTransactionUpdate", "PersonalTransactionOut",
    # personal advance (其他应付款/个人垫付)
    "PersonalAdvanceBase", "PersonalAdvanceCreate", "PersonalAdvanceOut",
    "PersonalAdvanceRepaymentCreate", "PersonalAdvanceRepaymentOut",
    "UnallocatedRepaymentCreate",
    "PersonalAdvanceSummary",
    "RepaymentAllocationCreate", "RepaymentAllocationOut",
    # finance
    "OpeningBalanceBase", "OpeningBalanceCreate", "OpeningBalancePreviewRequest", "OpeningBankBindRequest",
    "OpeningBalanceUpdate", "OpeningBalanceOut",
    "OpeningInventoryItem",
    "FixedAssetBase", "FixedAssetCreate", "FixedAssetUpdate", "FixedAssetOut",
    "FixedAssetWithInvoiceUpdate",
    "FixedAssetWithInvoiceUpdate",
    "FixedAssetListSummary", "FixedAssetListResponse", "InvoiceDisplaySummary",
    "IntangibleAssetBase", "IntangibleAssetCreate", "IntangibleAssetUpdate", "IntangibleAssetOut",
    "TaxReport", "TaxReportMonth", "IncomeTaxReport",
    "VATDeclaration", "VATDeclarationCreate", "VATDeclarationOut",
    "SurchargeDeclarationCreate", "SurchargeDeclarationOut",
    "DeclaredPeriodOut",
    "IncomeTaxPrepayment", "AssetDepreciationDetail",
    "BalanceSheet", "IncomeStatement",
    "CashFlowTransactionCreate", "CashFlowTransactionUpdate", "CashFlowTransactionOut",
    "CashFlowStatement",
    "BankAccountCreate",
    "InventoryAdjustmentCreate", "InventoryAdjustmentOut",
    "ProjectIssueCreate", "ProjectCostEntryCreate",
    "BankTransactionCreate", "BankTransactionOut", "BankTransactionListSummary", "BankTransactionListResponse",
    # qualification（小微资格期间事实）
    "QualificationFactCreate", "QualificationFactUpdate", "QualificationFactOut",
    "QualificationAssessmentOut", "QualificationSourceOut",
]
from .account import AccountLifecycleChange, AccountRetirementRequest  # noqa: F401  对外统一 schema

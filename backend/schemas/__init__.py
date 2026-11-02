# schemas 包统一导出
# 所有公共 schema 类从此处导出，确保 from schemas import XXX 向后兼容

from .account import (
    AccountOut, AccountUpdate, AccountCreate, TaxpayerIdentityCorrectionCreate,
)

from .common import (
    ReportOverview, PaginatedResponse, PersonalSummary,
)

from .product import ProductBase, ProductCreate, ProductUpdate, ProductOut

from .partner import (
    SupplierBase, SupplierCreate, SupplierUpdate, SupplierOut,
    CustomerBase, CustomerCreate, CustomerUpdate, CustomerOut,
)

from .order import (
    PurchaseItemCreate, PurchaseItemOut,
    PurchaseOrderCreate, PurchaseOrderUpdate, PurchaseOrderOut,
    SaleItemCreate, SaleItemOut,
    SaleOrderCreate, SaleOrderUpdate, SaleOrderOut,
    InventoryOut, InventoryAdjust, InventoryApprove,
    ReturnItemCreate, SaleReturnCreate, PurchaseReturnCreate,
)

from .invoice import (
    InvoiceBase, InvoiceCreate, InvoiceUpdate, InvoiceItemOut, InvoiceOut,
    InvoiceQuickCreate, InvoiceList, InvoiceWithFixedAssetCreate,
    FixedAssetBlock,
    DeriveAmountsLineInput, DeriveAmountsRequest,
    DeriveAmountsLineResult, DeriveAmountsResponse,
)

from .expense import ExpenseBase, ExpenseCreate, ExpenseUpdate, ExpenseOut, ExpenseListResponse

from .personal import (
    OperationLogOut,
    PersonalTransactionCreate, PersonalTransactionUpdate, PersonalTransactionOut,
)

from .personal_advance import (
    PersonalAdvanceBase, PersonalAdvanceCreate, PersonalAdvanceOut,
    PersonalAdvanceRepaymentCreate, PersonalAdvanceRepaymentOut,
    PersonalAdvanceSummary,
)

from .project import ProjectIssueCreate, ProjectCostEntryCreate

from .finance import (
    OpeningBalanceBase, OpeningBalanceCreate, OpeningBalanceUpdate, OpeningBalanceOut,
    FixedAssetBase, FixedAssetCreate, FixedAssetUpdate, FixedAssetOut, FixedAssetWithInvoiceUpdate,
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
from .bank import BankAccountBase, BankAccountCreate, BankAccountUpdate, BankAccountOut, BankAccountList

__all__ = [
    # account
    "AccountOut", "AccountUpdate", "AccountCreate",
    "TaxpayerIdentityCorrectionCreate",
    # common
    "ReportOverview", "PaginatedResponse", "PersonalSummary",
    # product
    "ProductBase", "ProductCreate", "ProductUpdate", "ProductOut",
    # partner
    "SupplierBase", "SupplierCreate", "SupplierUpdate", "SupplierOut",
    "CustomerBase", "CustomerCreate", "CustomerUpdate", "CustomerOut",
    # order
    "PurchaseItemCreate", "PurchaseItemOut",
    "PurchaseOrderCreate", "PurchaseOrderUpdate", "PurchaseOrderOut",
    "SaleItemCreate", "SaleItemOut",
    "SaleOrderCreate", "SaleOrderUpdate", "SaleOrderOut",
    "InventoryOut", "InventoryAdjust", "InventoryApprove",
    "ReturnItemCreate", "SaleReturnCreate", "PurchaseReturnCreate",
    # invoice
    "InvoiceBase", "InvoiceCreate", "InvoiceUpdate", "InvoiceItemOut", "InvoiceOut",
    "InvoiceQuickCreate", "InvoiceList", "InvoiceWithFixedAssetCreate",
    "DeriveAmountsLineInput", "DeriveAmountsRequest",
    "DeriveAmountsLineResult", "DeriveAmountsResponse",
    "FixedAssetBlock",
    # expense
    "ExpenseBase", "ExpenseCreate", "ExpenseUpdate", "ExpenseOut", "ExpenseListResponse",
    # personal
    "OperationLogOut",
    "PersonalTransactionCreate", "PersonalTransactionUpdate", "PersonalTransactionOut",
    # personal advance (其他应付款/个人垫付)
    "PersonalAdvanceBase", "PersonalAdvanceCreate", "PersonalAdvanceOut",
    "PersonalAdvanceRepaymentCreate", "PersonalAdvanceRepaymentOut",
    "PersonalAdvanceSummary",
    # finance
    "OpeningBalanceBase", "OpeningBalanceCreate", "OpeningBalanceUpdate", "OpeningBalanceOut",
    "FixedAssetBase", "FixedAssetCreate", "FixedAssetUpdate", "FixedAssetOut",
    "IntangibleAssetBase", "IntangibleAssetCreate", "IntangibleAssetUpdate", "IntangibleAssetOut",
    "TaxReport", "TaxReportMonth", "IncomeTaxReport",
    "VATDeclaration", "VATDeclarationCreate", "VATDeclarationOut",
    "SurchargeDeclarationCreate", "SurchargeDeclarationOut",
    "DeclaredPeriodOut",
    "IncomeTaxPrepayment", "AssetDepreciationDetail",
    "BalanceSheet", "IncomeStatement",
    "CashFlowTransactionCreate", "CashFlowTransactionUpdate", "CashFlowTransactionOut",
    "CashFlowStatement",
    "InventoryAdjustmentCreate", "InventoryAdjustmentOut",
]
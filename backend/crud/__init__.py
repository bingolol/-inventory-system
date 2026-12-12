"""crud 包：按领域拆分的 CRUD 操作，对外只暴露 `__all__` 里列出的名字

写操作已迁移至 commands 层，本包仅保留读取查询和少量仍被 router 直接调用的写操作。

本包是收窄过的门口：`crud.<name>` 与 `from crud import <name>` 只认 `__all__` 内的名字，
其余函数一律从子模块直取（`from crud.<子模块> import <函数>`）。
再导出只保留 router、MCP 工具和 main 启动自检直接调用的读法；子模块内的公有函数不自动进门口。
"""

from .base import (
    log_op,
    list_accounts, get_account, create_account, delete_account,
)
from .products import (
    list_products, get_product,
    list_inventory, get_stock_alerts,
)
from .partners import (
    list_suppliers, get_supplier,
    list_customers, get_customer,
)
from .orders import (
    list_purchase_orders, get_purchase_order,
    list_sale_orders, get_sale_order,
    sum_purchase_order_total_price, sum_sale_order_total_price,
)
from .personal import (
    list_personal_transactions,
    get_personal_summary,
    get_personal_category_summary, get_personal_monthly_summary,
)
from .personal_advances import (
    list_personal_advances, get_personal_advance,
    list_repayments_by_advance, get_repayment,
    get_personal_advance_summary, get_personal_advance_totals,
    list_unallocated_repayments, list_allocations_by_repayment,
)
from .finance import (
    get_opening_balance,
    list_opening_balances,
    get_latest_opening_balance,
    list_cash_flow_transactions,
    generate_cwbb_xqykjzz,
    create_fixed_asset, list_fixed_assets, update_fixed_asset,
)
from .logs import list_operation_logs
from .reports import get_overview, get_purchase_report, get_sale_report, get_trend

__all__ = [
    # base
    "log_op",
    "list_accounts", "get_account", "create_account", "delete_account",
    # products
    "list_products", "get_product",
    "list_inventory", "get_stock_alerts",
    # partners
    "list_suppliers", "get_supplier",
    "list_customers", "get_customer",
    # orders
    "list_purchase_orders", "get_purchase_order",
    "list_sale_orders", "get_sale_order",
    "sum_purchase_order_total_price", "sum_sale_order_total_price",
    # personal
    "list_personal_transactions",
    "get_personal_summary",
    "get_personal_category_summary", "get_personal_monthly_summary",
    # personal_advances
    "list_personal_advances", "get_personal_advance",
    "list_repayments_by_advance", "get_repayment",
    "get_personal_advance_summary", "get_personal_advance_totals",
    "list_unallocated_repayments", "list_allocations_by_repayment",
    # finance
    "get_opening_balance",
    "list_opening_balances",
    "get_latest_opening_balance",
    "list_cash_flow_transactions",
    "generate_cwbb_xqykjzz",
    "create_fixed_asset", "list_fixed_assets", "update_fixed_asset",
    # logs
    "list_operation_logs",
    # reports
    "get_overview", "get_purchase_report", "get_sale_report", "get_trend",
]

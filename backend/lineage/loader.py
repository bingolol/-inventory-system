"""「谁接入了血缘」的唯一清单与加载器（#204）

过去这张清单手抄在三处且互不一致：tests/invariants/check_truth_source.py（23 项）、
scripts/draw_lineage.py（18 项）、tests/invariants/test_lineage_registry.py（20 项）。
漏报的模块里，engine_income_tax 的 4 条 @reads 只藏在 engine_tax.py 与
tax_declaration_commands.py 的函数内 import，永远不会被模块级导入触发；MCP 侧
mcp_server/tools.py 的 2 条 @reads 也不在后端扫描范围内。三处各抄一份的结局是
「门禁看见的声明」取决于谁在跑。

这里只有一份：加进 DECLARATION_MODULES 的模块由 load_declarations() 导入，装饰器
在导入时求值并把声明写进 REGISTRY。tests/invariants/test_lineage_column_ref.py 用
AST 扫全仓真实写了装饰器的模块，与本清单做双向相等断言——漏一个或多一个都会红。

打包侧的边界：mcp_server 不在 PyInstaller 的收集范围内（inventory.spec 的 datas
只收 backend 子目录），桌面版加载它会失败并返回一条 failure。这不影响门禁，
因为 MCP 声明的可见性由护栏 G-38 的 AST 派生（直接读源码）保证。
"""
from __future__ import annotations

import importlib
import sys

from .registry import BACKEND_DIR, LineageDeclarationError

REPO_ROOT = BACKEND_DIR.parent

#: 写了 @writes/@reads/@derives 的全部模块（backend 用平铺名，MCP 侧带包前缀）
DECLARATION_MODULES: tuple[str, ...] = (
    # 引擎层
    "engine_bank",
    "engine_bank_reconcile",
    "engine_finance",
    "engine_fixed_asset",
    "engine_income_tax",
    "engine_intangible_asset",
    "engine_inventory",
    "services.journal_layout",
    "engine_ledger",
    "engine_receivable",
    "engine_tax",
    "finance_integration",
    # 命令层
    "commands.account_commands",
    "commands.bank_master_commands",
    "commands.bank_classification_commands",
    "commands.bank_reconcile",
    "commands.bank_reconciliation_observations",
    "commands.expense_commands",
    "commands.payment_commands",
    "commands.receipt_commands",
    "commands.reconciliation_observations",
    "services.payment_entry",
    "commands.opening_balance_commands",
    "commands.opening_bank_binding_commands",
    "commands.manual_cash_flow_commands",
    "commands.fixed_asset_commands",
    "commands.impact_bank_statement",
    "commands.impact_journal",
    "services.cash_original_evidence",
    "commands.impact_repayment_lifecycle",
    "commands.advance_creation_commands",
    "commands.advance_repayment_commands",
    "commands.advance_repayment_reversal_commands",
    "commands.advance_allocation_commands",
    "services.repayment_allocations",
    "commands.recurring_expense_commands",
    "commands.personal_commands",
    "commands.product_master_commands",
    "commands.inventory_adjustment_commands",
    "commands.project_commands",
    "commands.project_transfer_commands",
    "services.project_transfer_facts",
    "commands.reversal_ops",
    "commands.tax_declaration_commands",
    "commands.tax_payment_registration_commands",
    "services.order_intake",
    "commands.orders._invoice",
    "commands.orders._invoice_reversal",
    "commands.orders._invoice_impact",
    "commands.orders._lifecycle",
    "commands.orders._no_invoice",
    "commands.orders._no_invoice_sale",
    "commands.orders._order",
    "commands.orders._purchase",
    "commands.orders._sale",
    # CRUD / 报表 / 服务层
    "crud.base",
    "crud.invoice_linkage",
    "crud.products",
    "crud.reports",
    "domain.profit_basis",
    "crud.finance.cash_flow",
    "crud.finance.cash_flow_classifier",
    "crud.finance.fixed_assets",
    "crud.finance.intangible_assets",
    "crud.finance.tax_declarations",
    "services.report_statements",
    "services.accounts",
    "commands.pre_commit_snapshot",
    "services.expense_payment_allocations",
    "services.personal_advance_link",
    "services.fixed_asset_disposal_evidence",
    "services.project_reads",
    "services.receivable_aging",
    "services.purchase_original_source",
    "services.inventory_adjustment_source",
    "services.purchase_return_source",
    "services.reconciliation_inputs",
    "policy.taxpayer_context",
    "services.taxpayer_history",
    # 银行逐笔余额的读侧统一计算（#333）：@reads 声明对门禁可见
    "services.bank_balance",
    # 路由与政策层
    "routers.bank_reconcile",
    "routers.export",
    "routers.fixed_assets",
    "routers.inventory",
    "routers.opening_balances",
    "routers.products",
    "policy.entity_profile",
    # MCP 侧（仓库根同级包，需要 REPO_ROOT 在 sys.path 上）
    "mcp_server.tools",
)


def declaration_module_names() -> frozenset[str]:
    """清单的只读视图，供门禁做双向相等断言。"""
    return frozenset(DECLARATION_MODULES)


def _ensure_import_paths() -> None:
    """backend 平铺在 sys.path 上；mcp_server 要从仓库根解析。"""
    for path in (str(BACKEND_DIR), str(REPO_ROOT)):
        if path not in sys.path:
            sys.path.insert(0, path)


def load_declarations() -> list[str]:
    """导入全部声明模块，触发装饰器注册；返回「模块名: 错误」列表。

    空列表才是「全部声明都进了注册表」。调用方（扫描器/启动硬约束）必须把非空
    列表报出来：静默吞掉导入失败等于门禁少看一批声明。

    声明的存在性校验就在装饰器求值那一刻（见 registry.validate_column），
    所以坏声明在这里就是 LineageDeclarationError，不是返回一条 failure。
    """
    _ensure_import_paths()
    failures: list[str] = []
    for module_name in DECLARATION_MODULES:
        try:
            importlib.import_module(module_name)
        except LineageDeclarationError:
            raise                      # 声明写错不是环境故障，必须炸给调用方
        except Exception as error:  # noqa: BLE001 - 单个模块失败要记下继续加载其余模块
            failures.append(f"{module_name}: {type(error).__name__}: {error}")
    return failures

"""The stock domain may not pull report modules into transaction planning."""
import ast
from pathlib import Path

from domain import stock_valuation

_ROOT = Path(__file__).resolve().parents[2] / "backend"


def _imports(rel):
    tree = ast.parse((_ROOT / rel).read_text(encoding="utf-8"))
    result = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            result.extend((node.module or "", alias.name) for alias in node.names)
        elif isinstance(node, ast.Import):
            result.extend((alias.name, None) for alias in node.names)
    return result


def test_stock_valuation_consumers_reference_the_shared_source_not_reports():
    consumers = {
        "engine_inventory.py": "stock_move_delta",
        "rules/accounting_checks.py": "stock_components",
        "services/return_allocation.py": "sum_abs_cost",
        "services/opening_balance_rebuild.py": "stock_components",
        "services/business_readiness.py": "signed_stock_cost_case",
        "services/report_trace_snapshot.py": "stock_components",
        "reports/reconcile.py": "stock_components",
        "reports/inventory.py": "stock_components",
        "crud/reports.py": "signed_stock_cost_case",
    }
    for path, symbol in consumers.items():
        imports = _imports(path)
        assert ("domain.stock_valuation", symbol) in imports, path
        assert not any(module == "reports.inventory" and name in {
            "stock_components", "stock_move_delta", "sum_abs_cost", "signed_stock_cost_case",
        } for module, name in imports), path
    # No report, order workflow, or finance/bank engine belongs below the stock primitive.
    domain_imports = _imports("domain/stock_valuation.py")
    assert not any(module.startswith(("reports", "services", "commands", "crud", "engine_", "routers"))
                   for module, _ in domain_imports)
    assert not any(module.startswith("reports") for module, _ in _imports("engine_inventory.py"))
    for name in ("stock_move_delta", "stock_components", "sum_abs_cost", "signed_stock_cost_case"):
        assert getattr(stock_valuation, name).__module__ == "domain.stock_valuation"

"""Tax and report calculations share a lower-level basis, not a CRUD implementation."""
import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2] / "backend"


def test_profit_basis_has_no_reporting_dependency_and_sql_remains_independent():
    def tree(rel):
        return ast.parse((_ROOT / rel).read_text(encoding="utf-8"))

    def imported_symbols(node):
        imports = set()
        for statement in ast.walk(node):
            if isinstance(statement, ast.ImportFrom):
                imports.update((statement.module or "", alias.name) for alias in statement.names)
            elif isinstance(statement, ast.Import):
                imports.update((alias.name, "") for alias in statement.names)
        return imports

    basis = tree("domain/profit_basis.py")
    imports = imported_symbols(basis)
    assert not any(module.startswith(("crud", "reports", "services", "commands", "engine_"))
                   for module, _symbol in imports)
    for rel in ("engine_income_tax.py", "reports/engine.py"):
        assert ("domain.profit_basis", "compute_cumulative_profit") in imported_symbols(tree(rel))

    reconciliation = next(node for node in tree("reports/reconcile.py").body
                          if isinstance(node, ast.FunctionDef) and node.name == "independent_ledger_profit")
    assert {("domain.profit_basis", symbol) for symbol in (
        "REVENUE_CODES", "COST_CODES", "EXPENSE_CODES", "NON_OP_INCOME_CODES", "NON_OP_EXPENSE_CODES",
    )} <= imported_symbols(reconciliation)
    assert not any(symbol == "compute_cumulative_profit" for _module, symbol in
                   imported_symbols(reconciliation))
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id == "_sql_ledger_query" for node in ast.walk(reconciliation))
    assert not any(isinstance(node, ast.Call) and (
        isinstance(node.func, ast.Name) and node.func.id == "compute_cumulative_profit"
        or isinstance(node.func, ast.Attribute) and node.func.attr == "compute_cumulative_profit"
    ) for node in ast.walk(reconciliation))

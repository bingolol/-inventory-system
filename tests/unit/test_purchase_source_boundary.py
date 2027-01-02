"""Purchase source identities sit below both valuation and return layout."""
import ast
from pathlib import Path


BACKEND = Path(__file__).resolve().parents[2] / "backend"
ORIGINAL = "services.purchase_original_source"
EFFECTIVE = "services.purchase_effective_basis"
RETURN = "services.purchase_return_source"


def _tree(module):
    return ast.parse((BACKEND / (module.replace(".", "/") + ".py")).read_text(encoding="utf-8"))


def _imports(tree):
    """Include lazy imports and 'from services import sibling' dependencies."""
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.removeprefix("backend.") for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").removeprefix("backend.")
            if node.level == 1:
                module = f"services.{module}" if module else "services"
            modules.add(module)
            if module == "services":
                modules.update(f"services.{alias.name}" for alias in node.names)
    return modules


def _imported_symbols(tree, module):
    return {alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == module
            for alias in node.names}


def test_purchase_source_dependencies_are_one_way_even_for_lazy_imports():
    original = _tree(ORIGINAL)
    effective = _tree(EFFECTIVE)
    returns = _tree(RETURN)
    assert {"_invalid", "resolve_original_purchase_accounts"} == {
        node.name for node in original.body if isinstance(node, ast.FunctionDef)}
    assert {EFFECTIVE, RETURN}.isdisjoint(_imports(original))
    assert not any(name == "commands" or name.startswith("commands.") for name in _imports(original))
    assert ORIGINAL in _imports(effective)
    assert RETURN not in _imports(effective)
    assert {ORIGINAL, EFFECTIVE} <= _imports(returns)
    assert not any(isinstance(node, ast.FunctionDef) and node.name in {
        "_invalid", "resolve_original_purchase_accounts"} for tree in (effective, returns)
        for node in ast.walk(tree))
    assert RETURN in _imports(ast.parse(
        "def later():\n from services import purchase_return_source"))
    assert EFFECTIVE in _imports(ast.parse(
        "def later():\n from . import purchase_effective_basis"))
    assert RETURN in _imports(ast.parse(
        "def later():\n from .purchase_return_source import group_purchase_return_costs"))
    assert RETURN in _imports(ast.parse(
        "def later():\n from backend.services import purchase_return_source"))


def test_purchase_fact_consumers_import_the_original_owner_directly():
    for name in ("purchase_effective_basis", "purchase_invoice_supplement",
                 "personal_advance_link", "pre_commit_checks", "reconciliation_orders"):
        consumer = _tree(f"services.{name}")
        assert "resolve_original_purchase_accounts" in _imported_symbols(consumer, ORIGINAL), name
        assert "resolve_original_purchase_accounts" not in _imported_symbols(consumer, RETURN), name


def test_legacy_alias_and_lineage_belong_to_the_same_original_authority():
    from lineage import REGISTRY
    from lineage.loader import declaration_module_names
    from services import purchase_original_source, purchase_return_source

    assert purchase_return_source.resolve_original_purchase_accounts is purchase_original_source.resolve_original_purchase_accounts
    assert purchase_return_source._invalid is purchase_original_source._invalid
    declarations = declaration_module_names()
    assert {ORIGINAL, RETURN} <= declarations
    matches = [(record.func_module, record.field.path) for record in REGISTRY.reads
               if record.func_qualname == "resolve_original_purchase_accounts"]
    assert matches == [(ORIGINAL, "PurchaseOrder.inventory_account_code_l3")]

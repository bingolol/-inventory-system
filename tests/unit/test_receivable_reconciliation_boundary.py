"""Receivable effect planning must not depend back on its write commands."""
import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SERVICE = "services.receivable_reconciliation_plan"
COMMAND = "commands.receivable_reconciliation_commands"
IMPACT = "commands.impact_receivable_reconciliation"
READ_FACTS = {
    "ActualPair", "require_pair", "_invalid", "live_record", "_hash",
    "_confirmation_items", "requested_revert_ids", "_log_details",
    "latest_reconcile_logs", "_decision_matches", "_verify_prior_pair",
    "apply_replay", "apply_work", "revert_work",
}


def _tree(module):
    return ast.parse((ROOT / "backend" / (module.replace(".", "/") + ".py")).read_text(encoding="utf-8"))


def _imports(tree, package):
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.removeprefix("backend.") for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").removeprefix("backend.")
            if node.level == 1:
                module = f"{package}.{module}" if module else package
            modules.add(module)
            if module in {"commands", "services"}:
                modules.update(f"{module}.{alias.name}" for alias in node.names)
    return modules


def _imported_symbols(tree, module):
    return {alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == module
            for alias in node.names}


def _definitions(tree):
    return {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}


def _receiver_root(expr):
    while isinstance(expr, (ast.Attribute, ast.Call)):
        expr = expr.value if isinstance(expr, ast.Attribute) else expr.func
    return expr.id if isinstance(expr, ast.Name) else None


def test_reconciliation_source_owner_is_read_only_and_below_the_command_layer():
    service = _tree(SERVICE)
    commands = _tree(COMMAND)
    definitions = _definitions(service)
    assert READ_FACTS <= definitions.keys()
    assert READ_FACTS.isdisjoint(_definitions(commands))
    assert not any(name == "commands" or name.startswith("commands.") for name in _imports(service, "services"))
    write_calls = {"add", "add_all", "delete", "flush", "commit", "rollback", "execute",
                   "reconcile", "unreconcile_records", "with_for_update"}
    for name in READ_FACTS:
        calls = [node.func for node in ast.walk(definitions[name])
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
        # matched.add() is a local set operation, not Session.add().
        db_calls = {call.attr for call in calls if _receiver_root(call) == "db"}
        assert db_calls.isdisjoint(write_calls | {"update", "insert"}), name
        assert {call.attr for call in calls}.isdisjoint({"reconcile", "unreconcile_records"}), name
    # Authorization and writes still belong to the actual command boundary.
    assert {"_scope", "_actual_actor", "_validate_for_approval", "actual_confirmation_stamp",
            "ApplyReceiptReconciliationHandler", "RevertReceiptReconciliationHandler"} <= _definitions(commands).keys()
    assert "require_authorized_ledger" in _imported_symbols(commands, "ledger_authority")
    assert "ReceivableEngine" in _imported_symbols(commands, "engine_receivable")
    assert _receiver_root(ast.parse("db.query(Model).delete()", mode="eval").body.func) == "db"
    assert _receiver_root(ast.parse("matched.add(value)", mode="eval").body.func) == "matched"


def test_impact_and_mcp_preview_consume_the_same_source_without_reverse_dependency():
    impact = _tree(IMPACT)
    assert COMMAND not in _imports(impact, "commands")
    helpers = {"apply_replay", "apply_work", "revert_work", "require_pair",
               "live_record", "latest_reconcile_logs", "requested_revert_ids"}
    assert helpers <= _imported_symbols(impact, SERVICE)
    assert helpers | {"ActualPair", "_invalid"} <= _imported_symbols(_tree(COMMAND), SERVICE)

    mcp = ast.parse((ROOT / "mcp_server/tools.py").read_text(encoding="utf-8"))
    preview = _definitions(mcp)["_preview_receivable_reconciliation"]
    assert {"apply_replay", "apply_work", "revert_work"} <= _imported_symbols(preview, SERVICE)
    assert {"ApplyReceiptReconciliation", "RevertReceiptReconciliation"} == _imported_symbols(preview, COMMAND)
    assert "require_authorized_ledger" in _imported_symbols(preview, "ledger_authority")
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and isinstance(node.func.value, ast.Name) and node.func.value.id == "tool_dispatcher"
               and node.func.attr == "run_readonly" for node in ast.walk(preview))

    assert COMMAND in _imports(ast.parse(
        "def later():\n from commands import receivable_reconciliation_commands"), "commands")
    assert COMMAND in _imports(ast.parse(
        "def later():\n from .receivable_reconciliation_commands import apply_work"), "commands")
    assert COMMAND in _imports(ast.parse(
        "def later():\n from backend.commands import receivable_reconciliation_commands"), "commands")

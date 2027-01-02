"""Project write commands and effect plans consume one read-only source boundary."""
import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
READ_SERVICE = "services.project_reads"
COMMAND_MODULE = "commands.project_commands"


def _tree(path):
    return ast.parse((REPO_ROOT / path).read_text(encoding="utf-8"))


def _defined_functions(tree):
    return {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}


def _imported_symbols(tree, module):
    return {alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == module
            for alias in node.names}


def test_project_fact_owners_are_below_command_layer():
    read_facts = {
        "get_active_project", "issue_inventory_account_code", "find_advance_collections",
        "find_idempotent_entry", "matching_project_issue", "existing_unpaid_outsource",
        "verify_unpaid_outsource_replay", "assert_pending_labor_shape",
        "_require_project_cost_channel", "prepare_project_cost",
        "project_cost_journal_source", "project_bank_actual_amount",
    }
    service = _tree("backend/services/project_reads.py")
    commands = _tree("backend/commands/project_commands.py")
    assert read_facts <= _defined_functions(service)
    former_command_helpers = {
        "_get_project", "_issue_inventory_account_code", "_find_idempotent_entry",
        "_assert_pending_labor_shape", "_verify_unpaid_outsource_replay",
        "_normalize_idempotency_key",
    }
    assert (read_facts | former_command_helpers).isdisjoint(_defined_functions(commands))
    modules = [node.module for node in ast.walk(service) if isinstance(node, ast.ImportFrom)]
    modules.extend(alias.name for node in ast.walk(service) if isinstance(node, ast.Import)
                   for alias in node.names)
    assert not any(name and (name == "commands" or name.startswith("commands.")) for name in modules)
    assert {"get_active_project", "matching_project_issue", "prepare_project_cost",
            "project_cost_journal_source", "project_bank_actual_amount"} <= _imported_symbols(commands, READ_SERVICE)


def test_project_fact_consumers_import_the_shared_read_service():
    expected = {
        "backend/commands/impact_project_issue.py": {
            "get_active_project", "issue_inventory_account_code", "matching_project_issue"},
        "backend/commands/impact_project_cost.py": {
            "find_idempotent_entry", "assert_pending_labor_shape", "verify_unpaid_outsource_replay",
            "_require_project_cost_channel", "prepare_project_cost", "project_cost_journal_source",
            "project_bank_actual_amount"},
        "backend/services/advance_reversal_source.py": {"find_advance_collections"},
        "mcp_server/tools.py": {"matching_project_issue", "existing_unpaid_outsource"},
    }
    for path, symbols in expected.items():
        consumer = _tree(path)
        assert symbols <= _imported_symbols(consumer, READ_SERVICE), path
        assert symbols.isdisjoint(_imported_symbols(consumer, COMMAND_MODULE)), path
        if path in ("backend/commands/impact_project_issue.py", "backend/commands/impact_project_cost.py"):
            assert not _imported_symbols(consumer, COMMAND_MODULE), path

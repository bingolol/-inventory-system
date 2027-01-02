"""The bank fact policy is below adapters, never a command handler/dispatcher."""
import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SOURCE = "services.bank_action_source"
COMMAND_ADAPTERS = {
    "commands.bank_commands", "commands.finance_commands", "commands.bank_reversal_commands",
    "commands.bank_transaction_commands", "commands.bank_classification_commands",
    "commands.bank_master_commands",
}


def _imported_modules(tree):
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            modules.add(module)
            modules.update(f"{module}.{alias.name}" for alias in node.names)
    return modules


def _tree(path):
    return ast.parse((ROOT / path).read_text(encoding="utf-8"))


def test_bank_action_policy_does_not_depend_on_command_adapters():
    imports = _imported_modules(_tree("backend/services/bank_action_source.py"))
    assert not {name for name in imports if name == "commands" or name.startswith("commands.")}
    assert "services.bank_source" in imports


def test_bank_impact_uses_lower_source_policy_not_concrete_commands():
    imports = _imported_modules(_tree("backend/commands/impact_bank.py"))
    assert not COMMAND_ADAPTERS & imports
    assert SOURCE in imports


def test_bank_commands_and_mcp_previews_share_action_policy():
    for path in ("backend/commands/bank_transaction_commands.py", "backend/commands/bank_reversal_commands.py"):
        assert SOURCE in _imported_modules(_tree(path)), path
    tools = _tree("mcp_server/tools.py")
    previews = {node.name: node for node in tools.body if isinstance(node, ast.FunctionDef)}
    for name, obsolete in (("_create_bank_transaction_preview", "commands.bank_commands.resolve_bank_slip"),
                           ("_recognize_bank_transaction_preview", "commands.bank_commands.RecognizeBankTransactionHandler")):
        imported = _imported_modules(previews[name])
        assert SOURCE in imported and obsolete not in imported, name


def test_bank_adapter_import_scan_catches_nested_and_aliased_imports():
    sample = ast.parse("""def hidden():
    from commands import bank_commands as bank
    from commands.finance_commands import _validate_bank_reverse
    from commands.bank_reversal_commands import _validate_bank_reverse as reverse
    import commands.bank_transaction_commands
    import commands.bank_classification_commands
    import commands.bank_master_commands
    import commands.impact_bank
    """)
    assert COMMAND_ADAPTERS <= _imported_modules(sample)
    assert not COMMAND_ADAPTERS & _imported_modules(ast.parse("from services.bank_source import require_bank_source_status"))

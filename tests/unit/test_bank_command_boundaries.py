"""银行主档、流水和现金流分类各自注册，校验层不反向调用命令。"""
import ast
import importlib
from pathlib import Path

from commands.base import _registry
from lineage.loader import DECLARATION_MODULES

BACKEND = Path(__file__).resolve().parents[2] / "backend"
FACADE = "commands.bank_commands"
OWNERS = {
    "commands.bank_master_commands": ("CreateBankAccount", "UpdateBankAccount", "DeleteBankAccount"),
    "commands.bank_transaction_commands": ("CreateBankTransaction", "RecognizeBankTransaction", "CreateBankEntry"),
    "commands.bank_classification_commands": ("ClassifyBankTransaction", "RevokeBankTransactionClassification"),
}


def _imports(module):
    tree = ast.parse((BACKEND / (module.replace(".", "/") + ".py")).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    return names


def test_bank_owners_register_unique_exact_classes_and_facade_only_exports():
    facade = importlib.import_module(FACADE)
    for module, names in OWNERS.items():
        owner = importlib.import_module(module)
        for name in names:
            command, handler = getattr(owner, name), getattr(owner, name + "Handler")
            assert command.__module__ == handler.__module__ == module
            assert getattr(facade, name) is command and getattr(facade, name + "Handler") is handler
            assert _registry[command] is handler
            assert [c for c in _registry if c.__name__ == name] == [command]
    assert {"commands.bank_master_commands", "commands.bank_classification_commands"} <= set(DECLARATION_MODULES)
    assert FACADE not in DECLARATION_MODULES


def test_bank_policy_and_impact_do_not_import_command_adapters():
    policy = _imports("services.bank_classification_source")
    assert not any(n == "commands" or n.startswith("commands.") or n == "finance_integration" for n in policy)
    impact = _imports("commands.impact_bank_classification")
    assert FACADE not in impact and not set(OWNERS) & impact
    assert "services.bank_classification_source" in impact
    for module in OWNERS:
        assert not (set(OWNERS) | {FACADE}) & _imports(module), module

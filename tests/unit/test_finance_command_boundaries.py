"""Actual finance responsibilities, one shared registry and downward source dependencies."""
import ast
import inspect

import pytest

from commands import (
    finance_commands, opening_balance_commands, opening_bank_binding_commands,
    manual_cash_flow_commands, journal_reversal_commands, bank_reversal_commands,
)
from commands.base import get_registered_commands
from commands.runtime import initialize_business_runtime
from commands import impact_opening_create, impact_opening_binding, impact_journal_repair, impact_bank
from services import (
    opening_bank_allocations, opening_balance_rebuild, manual_cash_policy,
    bank_action_source, bank_reversal_evidence,
)


OWNERS = (
    (opening_balance_commands, ("CreateOpeningBalance", "ReverseOpeningSource")),
    (opening_bank_binding_commands, ("BindOpeningBankAllocations",)),
    (manual_cash_flow_commands, ("CreateCashFlowTransaction", "UpdateCashFlowTransaction",
                                 "DeleteCashFlowTransaction", "ReverseCashFlowTransaction")),
    (journal_reversal_commands, ("ReverseJournal",)),
    (bank_reversal_commands, ("ReverseBankTransaction",)),
)
COMMAND_OWNERS = {module.__name__ for module, _ in OWNERS} | {finance_commands.__name__}


def _imports(source, package):
    """Normalize absolute and local sibling imports, including lazy and aliased imports."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parent = package.split(".")
                prefix = ".".join(parent[:len(parent) - node.level + 1])
                module = ".".join(part for part in (prefix, node.module) if part)
            else:
                module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return {name.removeprefix("backend.") for name in names}


def _concrete_command_dependencies(source, package):
    imports = _imports(source, package)
    return {owner for owner in COMMAND_OWNERS
            if any(name == owner or name.startswith(owner + ".") for name in imports)}


def test_all_finance_commands_are_registered_once_by_the_actual_owner():
    initialize_business_runtime()
    registry = get_registered_commands()
    for module, names in OWNERS:
        for name in names:
            cmd = getattr(module, name)
            handler = getattr(module, name + "Handler")
            assert getattr(finance_commands, name) is cmd
            assert getattr(finance_commands, name + "Handler") is handler
            assert cmd.__module__ == handler.__module__ == module.__name__
            assert registry[cmd] is handler
            assert sum(model.__name__ == name for model in registry) == 1
    initialize_business_runtime()
    assert get_registered_commands() == registry


def test_compatibility_module_only_reexports_and_opening_preview_has_one_read_owner():
    tree = ast.parse(inspect.getsource(finance_commands))
    assert not any(isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                   for node in tree.body)
    assert finance_commands.preview_opening_bank_binding is opening_bank_allocations.preview_opening_bank_binding
    assert finance_commands.require_manual_cash_writes_enabled is manual_cash_policy.require_manual_cash_writes_enabled
    contracts = [getattr(manual_cash_flow_commands, name).contract for name in OWNERS[2][1]]
    assert all(contract is contracts[0] for contract in contracts)


@pytest.mark.parametrize("module", [
    impact_opening_create, impact_opening_binding, impact_journal_repair, impact_bank,
    opening_bank_allocations, opening_balance_rebuild, manual_cash_policy,
    bank_action_source, bank_reversal_evidence,
])
def test_lower_source_and_impact_never_import_concrete_finance_commands(module):
    assert not _concrete_command_dependencies(inspect.getsource(module), module.__package__)


@pytest.mark.parametrize("module", [module for module, _ in OWNERS])
def test_finance_owners_do_not_import_sibling_command_owners(module):
    assert not _concrete_command_dependencies(inspect.getsource(module), module.__package__)


@pytest.mark.parametrize(("source", "package", "expected"), [
    ("def plan():\n    from commands.finance_commands import ReverseJournal", "commands",
     "commands.finance_commands"),
    ("from commands import opening_balance_commands as opening", "services",
     "commands.opening_balance_commands"),
    ("from . import bank_reversal_commands as bank", "commands", "commands.bank_reversal_commands"),
    ("from backend.commands.journal_reversal_commands import ReverseJournal", "services",
     "commands.journal_reversal_commands"),
    ("from .manual_cash_flow_commands import CreateCashFlowTransaction", "commands",
     "commands.manual_cash_flow_commands"),
])
def test_dependency_scan_detects_real_reverse_import_shapes(source, package, expected):
    assert _concrete_command_dependencies(source, package) == {expected}

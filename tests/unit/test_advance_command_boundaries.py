"""The advance lifecycle has one registration surface and independent owners."""
import ast
import importlib
from pathlib import Path

from commands.base import _registry
from commands import personal_advance_commands as legacy
from lineage.loader import DECLARATION_MODULES

BACKEND = Path(__file__).resolve().parents[2] / "backend"
OWNERS = {
    "commands.advance_creation_commands": ("CreatePersonalAdvance",),
    "commands.advance_reversal_commands": ("CloseLinkedAdvance", "ReversePersonalAdvance"),
    "commands.advance_repayment_commands": ("RepayPersonalAdvance", "CreateUnallocatedRepayment"),
    "commands.advance_repayment_reversal_commands": (
        "ReversePersonalAdvanceRepayment", "ReverseUnallocatedRepayment"),
    "commands.advance_allocation_commands": ("AllocateRepayment", "ReverseRepaymentAllocation"),
}
FACADE = "commands.personal_advance_commands"
READ_OWNERS = ("services.advance_reversal_source", "services.repayment_facts")
ALLOCATION_OWNER = "services.repayment_allocations"
IMPACTS = ("commands.impact_advance_create", "commands.impact_advance_reverse",
           "commands.impact_linked_advance_close", "commands.impact_repayment",
           "commands.impact_repayment_lifecycle")


def _tree(module):
    return ast.parse((BACKEND / (module.replace(".", "/") + ".py")).read_text(encoding="utf-8"))


def _imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # All owner imports use explicit absolute names; reject relative
            # owner imports too, including function-local ones.
            if node.level:
                yield "commands." + (node.module or "")
            else:
                yield node.module or ""
                if node.module == "commands":
                    yield from ("commands." + alias.name for alias in node.names)


def _called_names(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                yield node.func.id
            elif isinstance(node.func, ast.Attribute):
                yield node.func.attr


def test_legacy_exports_are_the_exact_nine_single_registered_command_classes():
    names = set()
    for module, commands in OWNERS.items():
        owner = importlib.import_module(module)
        for name in commands:
            command = getattr(owner, name)
            handler = getattr(owner, name + "Handler")
            assert getattr(legacy, name) is command
            assert getattr(legacy, name + "Handler") is handler
            assert command.__module__ == handler.__module__ == module
            assert _registry[command] is handler
            assert [registered for registered in _registry if registered.__name__ == name] == [command]
            names.add(name)
    assert len(names) == 9
    # The MCP preview still uses the exact formal command owner's validator.
    assert legacy.preview_allocate_repayment is importlib.import_module(
        "commands.advance_allocation_commands").preview_allocate_repayment


def test_advance_owners_and_impacts_never_call_up_into_the_facade_or_sibling_commands():
    command_owners = set(OWNERS) | {FACADE}
    for module in (*OWNERS, *IMPACTS, "commands.repayment_audit"):
        tree = _tree(module)
        assert command_owners.isdisjoint(_imports(tree)), module
    facade = _tree(FACADE)
    assert not any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                   for node in ast.walk(facade)), "compatibility facade must not own business logic"
    for module in (*READ_OWNERS, ALLOCATION_OWNER):
        assert not any(name.split(".")[0] in {"commands", "routers", "mcp_server"}
                       for name in _imports(_tree(module))), module


def test_advance_allocation_owner_has_no_money_or_transaction_side_door():
    forbidden = {"post_journal", "reverse_journal", "BankEngine", "create_transaction",
                 "reverse_transaction", "commit", "rollback", "dispatch"}
    for module in ("commands.advance_allocation_commands", ALLOCATION_OWNER):
        assert forbidden.isdisjoint(_called_names(_tree(module))), module
    assert all(module in DECLARATION_MODULES for module in
               ("commands.advance_creation_commands", "commands.advance_repayment_commands",
                "commands.advance_repayment_reversal_commands", "commands.advance_allocation_commands",
                ALLOCATION_OWNER))
    assert FACADE not in DECLARATION_MODULES

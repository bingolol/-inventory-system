"""Static boundary for the single repayment read authority; no DB or command imports."""
import ast
from pathlib import Path


BACKEND = Path(__file__).resolve().parents[2] / "backend"
OWNER = "services.repayment_facts"
SOURCE = "services/repayment_facts.py"
IMPACT = ("commands/impact_repayment.py", "commands/impact_repayment_lifecycle.py")
CONSUMERS = {
    "services/repayment_allocations.py": {
        "active_allocated_for_advance", "advance_repayment_status",
        "repayment_allocation_status", "repayment_unallocated_total",
    },
    "commands/advance_repayment_commands.py": {
        "require_repayment_bank", "resolve_unallocated_bank_source",
    },
    "commands/advance_allocation_commands.py": {
        "active_allocated_for_advance", "repayment_unallocated_total",
    },
    "commands/impact_repayment_lifecycle.py": {
        "active_allocated_for_advance", "advance_repayment_status",
        "repayment_allocation_status", "repayment_unallocated_total", "require_repayment_bank",
    },
    "commands/impact_repayment.py": {"resolve_unallocated_bank_source"},
    "crud/personal_advances.py": {"repayment_unallocated_total"},
    "commands/month_end_pending.py": {"repayment_unallocated_total"},
    "commands/orders/_invoice_impact.py": {"active_allocated_for_advance"},
}
FACTS = set().union(*CONSUMERS.values(), {"repayment_allocated_total"})


def _tree(relative):
    return ast.parse((BACKEND / relative).read_text(encoding="utf-8"), filename=relative)


def _imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            yield "." * node.level + (node.module or "")


def _definitions(tree):
    return {node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_repayment_impact_does_not_import_the_command_owner():
    for path in IMPACT:
        for module in _imports(_tree(path)):
            assert module not in ("commands.personal_advance_commands", ".personal_advance_commands"), path
    for module in _imports(_tree(SOURCE)):
        assert module.split(".")[0] not in {"commands", "crud"}, module


def test_repayment_facts_defined_once_and_all_consumers_use_the_owner():
    assert FACTS <= _definitions(_tree(SOURCE))
    for path, names in CONSUMERS.items():
        tree = _tree(path)
        assert not (FACTS & _definitions(tree)), path
        imported = {alias.name for node in ast.walk(tree)
                    if isinstance(node, ast.ImportFrom) and node.module == OWNER
                    for alias in node.names}
        assert names <= imported, path
    for path in (*CONSUMERS, "commands/personal_advance_commands.py",
                 "commands/advance_repayment_reversal_commands.py"):
        assert not {"_advance_allocated_total", "_repayment_unallocated", "_compute_status"} & _definitions(_tree(path)), path


def test_repayment_fact_owner_does_not_write_business_rows():
    for node in ast.walk(_tree(SOURCE)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"add", "add_all", "delete", "flush", "commit", "rollback", "execute", "update"}

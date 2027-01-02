"""Tax preparation and original voucher evidence have one lower read authority."""
import ast
from pathlib import Path


BACKEND = Path(__file__).resolve().parents[2] / "backend"
COMMAND = "commands/tax_declaration_commands.py"
IMPACT = "commands/impact_tax_declaration.py"
READS = "services/tax_declaration_reads.py"
VOUCHER = "services/tax_voucher_source.py"
READ_MODULE = "services.tax_declaration_reads"
VOUCHER_MODULE = "services.tax_voucher_source"


def _tree(name):
    return ast.parse((BACKEND / name).read_text(encoding="utf-8"), filename=name)


def _imported(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            yield module
            yield from (module + "." + alias.name for alias in node.names)


def _functions(tree):
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}


def _names_from(tree, module):
    return {alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == module
            for alias in node.names}


def test_tax_impact_never_imports_the_declaration_command_owner():
    modules = set(_imported(_tree(IMPACT)))
    assert "commands.tax_declaration_commands" not in modules
    assert not {".tax_declaration_commands", "..tax_declaration_commands"} & modules
    for path in (READS, VOUCHER):
        assert not {name for name in _imported(_tree(path))
                    if name.lstrip(".").split(".")[0] == "commands"}, path


def test_tax_shared_preparation_has_one_read_owner_and_direct_consumers():
    read_facts = {"prepare_vat_declaration", "compute_vat_declaration_facts",
                  "prepare_income_tax_declaration", "prepare_surcharge_declaration",
                  "require_open_revision_voucher", "income_tax_incoming_facts", "tax_intent_effects"}
    voucher_facts = {"active_vat_transfer", "surcharge_original", "surcharge_components"}
    assert read_facts <= _functions(_tree(READS))
    assert voucher_facts <= _functions(_tree(VOUCHER))
    for path in (COMMAND, IMPACT):
        assert not (read_facts | voucher_facts) & _functions(_tree(path)), path
    assert read_facts <= _names_from(_tree(COMMAND), READ_MODULE)
    assert {"income_tax_incoming_facts", "tax_intent_effects"} <= _names_from(_tree(IMPACT), READ_MODULE)
    assert {"surcharge_components"} <= _names_from(_tree(IMPACT), VOUCHER_MODULE)
    assert {"active_vat_transfer", "surcharge_original", "surcharge_components"} <= _names_from(
        _tree(READS), VOUCHER_MODULE)
    assert "compute_vat_declaration_facts" in _names_from(
        _tree("commands/month_end_precheck.py"), READ_MODULE)


def test_tax_declaration_read_owner_does_not_post_or_mutate_session():
    for node in ast.walk(_tree(READS)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"post_journal", "reverse_journal", "dispatch", "begin_immediate"}
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "db"):
            assert node.func.attr not in {"add", "add_all", "delete", "flush", "commit", "rollback"}


def test_tax_mcp_read_consumers_import_actual_read_owner():
    moved = {"prepare_vat_declaration", "build_vat_override_preview",
             "prepare_surcharge_declaration", "prepare_income_tax_declaration",
             "income_tax_incoming_facts", "_income_tax_incoming_facts",
             "build_income_tax_override_preview", "compute_vat_declaration_facts"}
    root = BACKEND.parent
    for folder in (BACKEND, root / "mcp_server"):
        for path in folder.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            assert not moved & _names_from(tree, "commands.tax_declaration_commands"), path
    tools = _tree("../mcp_server/tools.py")
    resources = _tree("../mcp_server/resources.py")
    assert (moved - {"_income_tax_incoming_facts", "compute_vat_declaration_facts"}) <= _names_from(
        tools, READ_MODULE)
    assert "compute_vat_declaration_facts" in _names_from(resources, READ_MODULE)

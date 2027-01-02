"""Dependency direction for invoice fact readers and actual-impact planning."""
import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "backend"


def _imports(source, module):
    paths = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            paths.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = node.module or ""
            if node.level:
                name = resolve_name("." * node.level + name, module.rsplit(".", 1)[0])
            paths.add(name)
            paths.update(f"{name}.{alias.name}" for alias in node.names)
    return paths


def _forbidden(source, module, prefixes):
    return {name for name in _imports(source, module)
            if any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)}


@pytest.mark.parametrize("module, forbidden", [
    ("services.invoice_source", ("commands", "routers", "schemas", "mcp_server")),
    ("services.red_invoice", ("commands", "routers", "schemas", "mcp_server")),
    ("commands.orders._invoice", ("commands.orders._invoice_reversal", "commands.orders._reverse_invoice_impact", "commands.orders._red_cascade")),
    ("commands.orders._invoice_reversal", ("commands.orders._invoice", "commands.orders._invoice_impact", "commands.invoice_entry")),
    ("commands.orders._reverse_invoice_impact", ("commands.orders._invoice", "commands.orders._invoice_impact", "commands.orders._invoice_reversal", "commands.orders._red_cascade", "commands.invoice_entry")),
    ("commands.orders._red_cascade", ("commands.orders._invoice", "commands.orders._invoice_impact", "commands.orders._invoice_reversal", "commands.orders._reverse_invoice_impact")),
    ("services.invoice_partner", ("commands", "routers", "schemas", "mcp_server")),
    ("services.invoice_identity", ("commands", "routers", "schemas", "mcp_server")),
    ("services.asset_invoice_facts", ("commands", "routers", "schemas", "mcp_server")),
    ("domain.invoice_identity", ("services", "commands", "crud", "routers", "schemas")),
    ("domain.invoice_order_entry", ("services", "commands", "crud", "routers", "schemas")),
    ("domain.invoice_lines", ("services", "commands", "crud", "routers", "schemas")),
    ("commands.orders._invoice_impact", ("commands.orders._invoice", "commands.orders._invoice_orders", "commands.invoice_entry")),
    ("commands.orders._invoice_order_impact", ("commands.orders._invoice", "commands.orders._invoice_orders", "commands.invoice_entry")),
    ("commands.impact_asset_invoice_create", ("commands.orders._invoice", "commands.invoice_entry")),
])
def test_invoice_fact_modules_have_no_reverse_import(module, forbidden):
    path = ROOT.joinpath(*module.split(".")).with_suffix(".py")
    assert not _forbidden(path.read_text(encoding="utf-8"), module, forbidden)


def test_reverse_import_detection_includes_lazy_relative_and_alias_imports():
    module = "commands.orders._invoice_impact"
    examples = (
        'def plan():\n    from ._invoice import require_unique_invoice_number\n',
        'def plan():\n    from commands import invoice_entry as replay_owner\n',
        'def plan():\n    import commands.orders._invoice as writer\n',
        'def plan():\n    from ._invoice_orders import resolve_invoice_partner\n',
    )
    for source in examples:
        assert _forbidden(source, module, ("commands.orders._invoice", "commands.orders._invoice_orders", "commands.invoice_entry"))
    assert not _forbidden(
        "from services.invoice_identity import require_unique_invoice_number\n"
        "from services.invoice_partner import resolve_invoice_partner\n"
        "from domain.invoice_order_entry import validate_invoice_order_entry",
        module, ("commands.orders._invoice", "commands.orders._invoice_orders", "commands.invoice_entry"))


def test_compatibility_exports_remain_the_same_authoritative_functions():
    from commands.orders import _invoice_lines
    from commands import invoice_entry
    from domain import invoice_identity, invoice_lines, invoice_order_entry
    from schemas import invoice

    assert _invoice_lines.reject_duplicate_products is invoice_lines.reject_duplicate_products
    assert _invoice_lines.reject_duplicate_original_lines is invoice_lines.reject_duplicate_original_lines
    assert invoice.normalize_invoice_no is invoice_identity.normalize_invoice_no
    assert invoice.normalize_invoice_code is invoice_identity.normalize_invoice_code
    assert invoice_entry.validate_invoice_order_entry is invoice_order_entry.validate_invoice_order_entry


def test_link_reader_does_not_share_the_difference_writer_and_only_handler_calls_writer():
    linkage = ROOT / "crud/invoice_linkage.py"
    tree = ast.parse(linkage.read_text(encoding="utf-8"))
    validation = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                      and node.name == "validate_link_target")
    write_calls = {"add", "delete", "flush", "commit", "_register_purchase_invoice_discrepancy"}
    calls = {node.func.id if isinstance(node.func, ast.Name) else node.func.attr
             for node in ast.walk(validation) if isinstance(node, ast.Call)
             and isinstance(node.func, (ast.Name, ast.Attribute))}
    assert not calls & write_calls

    direct_callers = []
    for path in sorted(ROOT.rglob("*.py")):
        tree = ast.parse(path.read_bytes())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                isinstance(node.func, ast.Name) and node.func.id == "_register_purchase_invoice_discrepancy"
                or isinstance(node.func, ast.Attribute) and node.func.attr == "_register_purchase_invoice_discrepancy"
            ):
                direct_callers.append(path.relative_to(ROOT).as_posix())
    assert direct_callers == ["commands/orders/_invoice.py"] * 2

def test_invoice_order_plans_and_dispatch_share_one_read_only_party_source():
    from commands.orders import _invoice_impact, _invoice_order_impact, _invoice_orders
    from services.invoice_partner import resolve_invoice_partner

    for consumer in (_invoice_impact, _invoice_order_impact, _invoice_orders):
        assert consumer.resolve_invoice_partner is resolve_invoice_partner
    tree = ast.parse((ROOT / "services/invoice_partner.py").read_text(encoding="utf-8"))
    calls = {node.func.id if isinstance(node.func, ast.Name) else node.func.attr
             for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, (ast.Name, ast.Attribute))}
    assert not calls & {"add", "delete", "flush", "commit", "execute", "dispatch"}


def test_red_plan_forbids_writer_or_general_invoice_impact_even_when_imported_lazily():
    module = "commands.orders._reverse_invoice_impact"
    forbidden = ("commands.orders._invoice", "commands.orders._invoice_impact",
                 "commands.orders._invoice_reversal", "commands.orders._red_cascade")
    for source in (
        "def plan():\n    from ._red_cascade import sale_original_cost\n",
        "def validate():\n    from ._invoice_impact import resolve_invoice_source_link\n",
        "from commands.orders import _invoice as general_writer",
        "import commands.orders._invoice_reversal as writer",
    ):
        assert _forbidden(source, module, forbidden)
    assert not _forbidden(
        "from services.invoice_source import resolve_invoice_source_link\n"
        "from services.red_invoice import sale_original_cost", module, forbidden)
    assert _forbidden("from ._invoice_reversal import ReverseInvoice",
                      "commands.orders._invoice", ("commands.orders._invoice_reversal",))


def test_red_and_general_commands_keep_exact_registered_owners_and_lineage():
    from commands import ReverseInvoice as public_reverse, orders
    from commands.base import get_registered_commands
    from commands.orders import _invoice, _invoice_reversal
    from commands.runtime import initialize_business_runtime
    from lineage import REGISTRY
    from lineage.loader import declaration_module_names

    initialize_business_runtime()
    registry = get_registered_commands()
    for command, handler in (
        (_invoice_reversal.ReverseInvoice, _invoice_reversal.ReverseInvoiceHandler),
        (_invoice_reversal.PostRedInvoiceAdjustment, _invoice_reversal.PostRedInvoiceAdjustmentHandler),
    ):
        assert registry[command] is handler
        assert sum(cls.__name__ == command.__name__ for cls in registry) == 1
        assert not hasattr(_invoice, command.__name__)
        assert not hasattr(_invoice, handler.__name__)
        assert command.contract.impact is not None
    assert orders.ReverseInvoice is public_reverse is _invoice_reversal.ReverseInvoice
    assert registry[_invoice.CreateInvoice] is _invoice.CreateInvoiceHandler
    assert registry[_invoice.UpdateInvoice] is _invoice.UpdateInvoiceHandler
    assert "commands.orders._invoice_reversal" in declaration_module_names()
    assert "commands.orders._invoice" in declaration_module_names()
    # The real old lineage responsibility moved, rather than being dropped or
    # duplicated; check exact declared fields and writer/reader function.
    owner = ("commands.orders._invoice_reversal", "ReverseInvoiceHandler.handle")

    def declarations(records):
        return [(x.func_module, x.func_qualname) for x in records
                if x.func_qualname == owner[1]]

    assert declarations(REGISTRY.writers_for("Invoice.booked_date_l1")) == [owner]
    for field in ("TaxpayerTypeHistory.taxpayer_type_l3", "Product.track_inventory_l3",
                  "Invoice.issue_date_l1", "Invoice.change_date_l1"):
        assert declarations(REGISTRY.readers_for(field)) == [owner]
    initialize_business_runtime()
    assert get_registered_commands() == registry


def test_red_and_general_plans_share_exact_business_and_cost_readers():
    from commands.orders import _invoice_impact, _red_cascade, _reverse_invoice_impact
    from services.invoice_source import resolve_invoice_source_link
    from services.red_invoice import sale_original_cost

    assert _invoice_impact.resolve_invoice_source_link is resolve_invoice_source_link
    assert _reverse_invoice_impact.resolve_invoice_source_link is resolve_invoice_source_link
    assert _reverse_invoice_impact.sale_original_cost is sale_original_cost
    assert _red_cascade.sale_original_cost is sale_original_cost
    for filename, name in (("invoice_source.py", "resolve_invoice_source_link"),
                           ("red_invoice.py", "sale_original_cost")):
        source = ROOT / "services" / filename
        fn = next(node for node in ast.parse(source.read_text(encoding="utf-8")).body
                  if isinstance(node, ast.FunctionDef) and node.name == name)
        calls = {n.func.id if isinstance(n.func, ast.Name) else n.func.attr
                 for n in ast.walk(fn) if isinstance(n, ast.Call)
                 and isinstance(n.func, (ast.Name, ast.Attribute))}
        assert not calls & {"add", "delete", "flush", "commit", "execute", "dispatch", "post_journal"}

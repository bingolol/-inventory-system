"""Product master data and the count lifecycle must not depend on each other."""
import ast
from importlib import import_module
from pathlib import Path
from decimal import Decimal

import pytest

from commands.base import _registry
from commands import product_commands as legacy
from services import inventory_adjustment_source as source
from errors import BusinessError, ErrorCode

BACKEND = Path(__file__).resolve().parents[2] / "backend"
OWNERS = {
    "commands.product_master_commands": ("CreateProduct", "UpdateProduct", "DeleteProduct"),
    "commands.inventory_adjustment_commands": ("AdjustInventory", "ApproveInventoryAdjustment", "PostInventoryApproval",
                                               "ReverseInventoryAdjustment", "ReverseInventoryVoucher"),
}
FACADE = "commands.product_commands"
SOURCE = "services.inventory_adjustment_source"
IMPACT = "commands.impact_inventory_adjustment"


def _tree(module):
    return ast.parse((BACKEND / (module.replace(".", "/") + ".py")).read_text(encoding="utf-8"))


def _imports(module):
    for node in ast.walk(_tree(module)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = "commands." + (node.module or "") if node.level else node.module or ""
            yield name
            if name in ("commands", "commands."):
                yield from ("commands." + alias.name for alias in node.names)


def test_existing_command_imports_resolve_to_the_exact_eight_registered_owner_classes():
    for module, names in OWNERS.items():
        owner = import_module(module)
        for name in names:
            command, handler = getattr(owner, name), getattr(owner, name + "Handler")
            assert getattr(legacy, name) is command and getattr(legacy, name + "Handler") is handler
            assert command.__module__ == handler.__module__ == module
            assert _registry[command] is handler
            assert [registered for registered in _registry if registered.__name__ == name] == [command]
    assert legacy._approval_payload is source.approval_payload
    assert legacy.LOSS_DISPOSITION_ACCOUNTS is source.LOSS_DISPOSITION_ACCOUNTS
    assert legacy.GAIN_DISPOSITION == source.GAIN_DISPOSITION
    assert legacy.APPROVAL_SOURCE_MODEL == source.APPROVAL


def test_master_stocktake_and_source_dependencies_are_one_way_including_local_imports():
    owners = set(OWNERS) | {FACADE}
    for module in (*OWNERS, IMPACT, SOURCE):
        assert owners.isdisjoint(_imports(module)), module
    assert all(not name.startswith(("commands", "routers", "mcp_server")) for name in _imports(SOURCE))
    assert not any(isinstance(node, (ast.FunctionDef, ast.ClassDef)) for node in ast.walk(_tree(FACADE)))
    forbidden_calls = {"dispatch", "post_journal", "reverse_journal", "InventoryEngine", "commit", "rollback"}
    master = _tree("commands.product_master_commands")
    assert not any(isinstance(node, ast.Call) and (getattr(node.func, "id", None) in forbidden_calls
                   or getattr(node.func, "attr", None) in forbidden_calls) for node in ast.walk(master))
    assert IMPACT not in _imports("commands.product_master_commands")
    assert SOURCE not in _imports("commands.product_master_commands")


def test_shared_only_payload_preserves_explicit_gain_loss_accounts_and_rejects_invalid_intent():
    from operation_result import EntityType
    common = {"source_model": source.APPROVAL, "source_id": 17, "date": "2026-06-15", "amount": Decimal("60")}
    for disposition, account in (("management", "6601"), ("compensation", "1221"), ("abnormal", "6701")):
        assert source.approval_payload(17, "loss", Decimal("60"), disposition, "2026-06-15", "6601") == (
            EntityType.INVENTORY_LOSS_APPROVED, {**common, "loss_account_code": account})
    for account in ("6601", "6301"):
        assert source.approval_payload(17, "gain", Decimal("60"), "gain", "2026-06-15", account) == (
            EntityType.INVENTORY_GAIN_APPROVED, {**common, "gain_account_code": account})
    for direction, disposition, account in (("loss", "gain", "6601"), ("gain", "management", "6601"),
                                            ("gain", "gain", "1405"), ("unknown", "gain", "6601")):
        with pytest.raises(BusinessError) as exc:
            source.approval_payload(17, direction, Decimal("60"), disposition, "2026-06-15", account)
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

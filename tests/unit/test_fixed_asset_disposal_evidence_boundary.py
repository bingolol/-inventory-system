"""Original disposal readback is one asset-owned authority, not a writing engine."""
import ast
from pathlib import Path


BACKEND = Path(__file__).resolve().parents[2] / "backend"
SOURCE = "services.fixed_asset_disposal_evidence"


def _source(path):
    return ast.parse((BACKEND / path).read_text(encoding="utf-8"))


def _imports(tree):
    names = set()
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            names.update(alias.name for alias in item.names)
        elif isinstance(item, ast.ImportFrom):
            module = item.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in item.names)
    return names


def test_readonly_disposal_evidence_has_no_writing_asset_or_bank_adapter_dependency():
    imports = _imports(_source("services/fixed_asset_disposal_evidence.py"))
    assert not {name for name in imports if name.startswith(("engine_fixed_asset", "commands.", "services.bank_source"))}
    assert "services.general_ledger_identity.get_existing_ledger_id" in imports


def test_disposal_consumers_use_public_asset_evidence_directly():
    cases = {
        "engine_fixed_asset.py": {"read_fixed_asset_disposal_receipt"},
        "commands/impact_asset_disposal.py": {"read_fixed_asset_disposal_receipt"},
        "services/bank_source.py": {"read_fixed_asset_disposal_receipts", "read_disposal_asset_presence"},
    }
    for path, ports in cases.items():
        tree = _source(path)
        assert {f"{SOURCE}.{name}" for name in ports} <= _imports(tree), path
        calls = {node.func.id for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
        assert ports <= calls, path
        assert not {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                    and node.attr in {"_existing_disposal_receipt", "_existing_disposal_receipts"}}, path
    bank = _imports(_source("services/bank_source.py"))
    assert not {name for name in bank if name.startswith("engine_fixed_asset") or name == "models.FixedAsset"}
    engine = _source("engine_fixed_asset.py")
    assert not {node.name for node in ast.walk(engine) if isinstance(node, ast.FunctionDef)
                and node.name in {"_existing_disposal_receipt", "_existing_disposal_receipts", "_disposal_receipt_from_evidence"}}

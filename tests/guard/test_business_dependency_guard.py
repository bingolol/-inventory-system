"""Business command/effect cycles must be rejected even inside functions."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from business_dependency_guard import (
    backend_dependencies, business_dependencies, check_backend_dependency_cycles,
    check_business_dependency_cycles,
)  # noqa: E402


def _write(root: Path, name: str, text: str):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_real_business_modules_are_acyclic():
    root = Path(__file__).resolve().parents[2] / "backend" / "commands"
    ok, detail = check_business_dependency_cycles(root)
    assert ok, detail


def test_local_and_relative_imports_cannot_hide_business_cycles(tmp_path):
    root = tmp_path / "commands"
    _write(root, "a.py", "def read():\n    from .nested.b import value\n")
    _write(root, "nested/b.py", "value = 1\n")
    ok, _ = check_business_dependency_cycles(root)
    assert ok
    assert business_dependencies(root)["commands.a"] == {"commands.nested.b"}
    _write(root, "nested/b.py", "def validate():\n    from ..a import read\n")
    ok, detail = check_business_dependency_cycles(root)
    assert not ok and "commands.a" in detail and "commands.nested.b" in detail


def test_missing_business_modules_fail_closed(tmp_path):
    ok, detail = check_business_dependency_cycles(tmp_path / "commands")
    assert not ok and "失效" in detail


def test_real_backend_business_layers_are_acyclic():
    root = Path(__file__).resolve().parents[2] / "backend"
    ok, detail = check_backend_dependency_cycles(root)
    assert ok, detail


def test_cross_layer_cycle_and_qualified_local_import_are_detected(tmp_path):
    root = tmp_path / "backend"
    _write(root, "services/source.py", "def read():\n    from backend.engine_example import run\n")
    _write(root, "engine_example.py", "def run():\n    from services.source import read\n")
    assert backend_dependencies(root)["services.source"] == {"engine_example"}
    ok, detail = check_backend_dependency_cycles(root)
    assert not ok and "services.source" in detail and "engine_example" in detail
    _write(root, "engine_example.py", "def run():\n    return 1\n")
    assert check_backend_dependency_cycles(root)[0]

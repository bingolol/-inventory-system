"""报表下钻的实际 owner 与依赖方向；不以文件大小作为边界。"""
import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2] / "backend"
FACADE = "services.report_trace"
SNAPSHOT = "services.report_trace_snapshot"
SOURCES = "services.report_trace_sources"
COMPARISON = "services.report_trace_comparison"
RULES = "services.report_trace_rules"
ALLOWED_TRACE_DEPENDENCIES = {
    SNAPSHOT: set(),
    SOURCES: {SNAPSHOT},
    COMPARISON: {SNAPSHOT},
    RULES: set(),
    FACADE: {SNAPSHOT, SOURCES, COMPARISON, RULES},
}


def _raw_imports(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level == 1:
                    yield from (f"services.{node.module}" if node.module else f"services.{alias.name}"
                                for alias in node.names)
                else:
                    yield f"{'.' * node.level}{node.module}"
            elif node.module in ("services", "backend.services"):
                yield from (f"{node.module}.{alias.name}" for alias in node.names)
            elif node.module:
                yield node.module


def _imports(source):
    return (name.removeprefix("backend.") for name in _raw_imports(source))


def _violations(module, source):
    return {
        imported for imported in _imports(source)
        if (imported in ALLOWED_TRACE_DEPENDENCIES
            and imported not in ALLOWED_TRACE_DEPENDENCIES[module])
        or imported.startswith(("commands", "routers", "handlers", "mcp_server",
                                "backend.commands", "backend.routers", "backend.handlers"))
    }


@pytest.mark.parametrize("module", list(ALLOWED_TRACE_DEPENDENCIES))
def test_actual_trace_dependencies_are_directed(module):
    file = BACKEND / (module.replace(".", "/") + ".py")
    assert not _violations(module, file.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("module", "source", "expected"), [
    (SNAPSHOT, "from services import report_trace", FACADE),
    (SNAPSHOT, "from backend.services import report_trace", FACADE),
    (SNAPSHOT, "def f():\n  from .report_trace_comparison import compare_trace_row", COMPARISON),
    (SOURCES, "from services.report_trace_comparison import compare_trace_row", COMPARISON),
    (COMPARISON, "import services.report_trace_sources", SOURCES),
    (RULES, "from . import report_trace_snapshot", SNAPSHOT),
    (RULES, "def f():\n  from commands.base import dispatch", "commands.base"),
])
def test_trace_dependency_guard_rejects_reverse_or_cross_layer_import(module, source, expected):
    assert _violations(module, source) == {expected}


def test_snapshot_and_comparison_have_single_owner_and_existing_entrypoints():
    from services import (report_trace, report_trace_snapshot, report_trace_sources,
                          report_trace_comparison, report_trace_rules)
    assert report_trace.SnapshotFactSource is report_trace_snapshot.SnapshotFactSource
    assert report_trace._aml_rows is report_trace_snapshot._aml_rows
    assert report_trace.build_version_source_chain is report_trace_sources.build_version_source_chain
    assert report_trace.version_source_target_key is report_trace_sources.version_source_target_key
    assert report_trace.attach_display_refs is report_trace_sources.attach_display_refs
    assert report_trace._previous_period is report_trace_comparison.previous_trace_period
    assert report_trace._report_type is report_trace_comparison.require_trace_report_type
    assert report_trace.rules_for_trace is report_trace_rules.rules_for_trace
    assert report_trace.build_number_trace.__module__ == FACADE
    assert report_trace.build_warning_trace.__module__ == FACADE


def test_version_command_uses_source_owner_without_downward_ui_dependency():
    source = (BACKEND / "commands/report_version_commands.py").read_text(encoding="utf-8")
    imports = set(_imports(source))
    assert SOURCES in imports
    assert FACADE not in imports

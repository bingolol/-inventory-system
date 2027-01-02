"""The report and correction read paths must not call the transaction or each other."""
import ast
from inspect import Parameter, signature
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

import commands.month_end_precheck as precheck
from commands.month_end_preview import preview_month_close
from services.correction_flow import _whole_ledger_release, recheck_correction


def _imports(source):
    modules = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def test_read_core_does_not_depend_on_transaction_or_summary():
    root = Path(__file__).resolve().parents[2] / "backend"
    core = _imports((root / "commands/month_end_precheck.py").read_text())
    assert "commands.month_end" not in core
    assert "commands.month_end_preview" not in core
    assert "commands.reconciliation_summary" not in core
    summary = _imports((root / "commands/reconciliation_summary.py").read_text())
    assert "commands.month_end_precheck" in summary
    assert "commands.month_end_preview" not in summary
    assert "commands.month_end" not in summary
    correction = _imports((root / "services/correction_flow.py").read_text())
    assert not {name for name in correction if name.startswith("commands.month_end")}
    assert "commands.month_end" not in _imports((root / "commands/month_end_read.py").read_text())
    # A local import must be visible too; merely making an import lazy cannot
    # turn a reverse dependency into an acceptable one.
    assert "commands.month_end_preview" in _imports(
        "def later():\n from commands.month_end_preview import preview_month_close")


def test_core_read_failure_keeps_the_same_blocking_view(monkeypatch):
    def fail(*args, **kwargs):
        raise OperationalError("SELECT failed", {}, RuntimeError("synthetic"))
    monkeypatch.setattr(precheck, "_build_preview", fail)
    core = precheck.read_month_end_precheck(None, 1, "2026-06")
    assert core.failure_reason and core.business is None
    assert core.preview["can_close"] is False
    assert core.preview["bank_reconciliation"]["all_confirmed"] is False
    assert "reconciliation" not in core.preview
    public = preview_month_close(None, 1, "2026-06")
    assert public["can_close"] is False and public["blockers"] == core.preview["blockers"]
    assert public["reconciliation"]["release_conditions"]["ready"] is False


def test_correction_uses_required_application_gate_result_and_never_calls_it_when_month_missing():
    assert signature(recheck_correction).parameters["read_month_end_preview"].default is Parameter.empty
    with pytest.raises(TypeError, match="read_month_end_preview"):
        recheck_correction(None, 5, anomaly_key="synthetic")
    calls = []

    def blocked(db, account_id, period):
        calls.append((db, account_id, period))
        return {"can_close": False, "closed_state": {"closed": True},
                "blockers": [{"code": "VALIDATION_ERROR", "message": "另一实际差异", "condition": "duplicate_entry"}]}

    value = _whole_ledger_release(None, 5, "2026-06", read_month_end_preview=blocked)
    assert calls == [(None, 5, "2026-06")]
    assert value["can_close"] is False and value["closed"] is True
    assert value["blockers"] == [{"code": "VALIDATION_ERROR", "message": "另一实际差异", "condition": "duplicate_entry"}]
    no_month = _whole_ledger_release(None, 5, None, read_month_end_preview=blocked)
    assert calls == [(None, 5, "2026-06")] and no_month["can_close"] is None

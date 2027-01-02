"""Shared GL impact has no bank default; mixed adapters partition every actual record."""
import ast
from inspect import Parameter, signature
from pathlib import Path

from commands import impact_bank, impact_journal
from commands.impact_contract import LedgerScope, RowRef


COMMANDS = Path(__file__).resolve().parents[2] / "backend" / "commands"
SHARED_IMPORTS = {
    "datetime", "decimal", "collections", "commands.impact_contract",
    "commands.impact_runtime", "errors", "lineage", "models_finance",
    "operation_result", "services.journal_layout",
}
BANK_ONLY_HELPERS = {"_bank_journal_permits", "_journal_scope_permits", "observe_bank_posting"}
BANK_TABLES = {"bank_transactions", "bank_accounts"}


def _shared_dependency_violations(tree):
    imports = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names
    }
    bank_values = {
        node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
        and isinstance(node.value, str) and node.value in BANK_TABLES | {"bank_entry", "bank_fee_entry"}
    }
    bank_enum_members = {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
        and node.attr in {"BANK_ENTRY", "BANK_FEE_ENTRY"}
    }
    return (imports - SHARED_IMPORTS) | bank_values | bank_enum_members


def test_shared_journal_has_only_shared_dependencies_and_explicit_source_contract():
    source = (COMMANDS / "impact_journal.py").read_text(encoding="utf-8")
    assert not _shared_dependency_violations(ast.parse(source))
    # Reject alias imports and implicit bank defaults, including when neither
    # is called in the current positive scenario.
    assert _shared_dependency_violations(ast.parse("from commands import impact_bank")) == {"commands"}
    assert _shared_dependency_violations(ast.parse("import commands.impact_bank as hidden")) == {
        "commands.impact_bank"}
    assert _shared_dependency_violations(ast.parse("fallback = {'bank_entry': 'bank_transactions'}")) == {
        "bank_entry", "bank_transactions"}
    assert _shared_dependency_violations(ast.parse("fallback = EntityType.BANK_FEE_ENTRY")) == {"BANK_FEE_ENTRY"}
    observer = signature(impact_journal.observe_journal_posting).parameters
    planner = signature(impact_journal.journal_layout_permits).parameters
    assert all(observer[name].default is Parameter.empty for name in ("source_models", "audit_targets"))
    assert all(planner[name].default is Parameter.empty for name in ("source_type", "source_slot"))


def test_all_direct_journal_scope_callers_require_exact_line_amounts():
    """No new caller can silently fall back to account-only physical permits."""
    for file in sorted(COMMANDS.rglob("*.py")):
        tree = ast.parse(file.read_bytes())
        direct_names = {"journal_scope_permits"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "commands.impact_journal":
                direct_names.update(alias.asname or alias.name for alias in node.names
                                    if alias.name == "journal_scope_permits")
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and (isinstance(node.func, ast.Name) and node.func.id in direct_names
                         or isinstance(node.func, ast.Attribute) and node.func.attr == "journal_scope_permits")):
                keywords = {kw.arg for kw in node.keywords}
                assert {"line_layout", "line_amounts"} <= keywords, (file, node.lineno)


def _uses_actual_bank_permits(tree):
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "WritePermit"
        and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
        and node.args[1].value in BANK_TABLES
        for node in ast.walk(tree)
    )


def test_domain_gl_callers_use_shared_layer_and_bank_composition_requires_bank_effects():
    actual_shared_callers, actual_mixed_callers = set(), set()
    for file in sorted(COMMANDS.rglob("*.py")):
        tree = ast.parse(file.read_bytes())
        imported_bank = {
            alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "commands.impact_bank"
            for alias in node.names
        }
        imported_shared = {
            alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "commands.impact_journal"
            for alias in node.names
        }
        # The real bank-fee adapter supplies actual fee amount/direction and
        # uses the bank-origin defaults; no other business imports them.
        if imported_bank & BANK_ONLY_HELPERS:
            assert file.name == "impact_bank_fee.py"
            assert _uses_actual_bank_permits(tree)
        if "observe_bank_and_journal_posting" in imported_bank:
            assert _uses_actual_bank_permits(tree), file
            actual_mixed_callers.add(file.name)
        actual_shared_callers.update(
            {file.name} if imported_shared & {"journal_layout_permits", "journal_scope_permits", "observe_journal_posting"} else set())
    assert len(actual_shared_callers) > 20
    assert {"impact_payment.py", "impact_tax_declaration.py", "_impact.py"} <= actual_shared_callers
    assert {"impact_asset_disposal.py", "impact_project_cost.py", "impact_repayment_lifecycle.py"} <= actual_mixed_callers
    assert not _uses_actual_bank_permits(ast.parse("x = WritePermit('voucher', 'account_moves', op, role)"))


def _comparison_scope():
    # Only a synthetic scope for a pure partition/unknown-effect comparison.
    # Real ledger authorization is covered by the HTTP regressions.
    return LedgerScope(11, "ledger-X", "work-X", "instance-X", "restore-X", "user-X", "session-X",
                       gl_ledger_id=21, lifecycle_revision=1, session_kind="browser",
                       membership_generation="workspace_admin")


def test_shared_gl_observer_rejects_undeclared_bank_records_instead_of_consuming_them():
    scope = _comparison_scope()
    records = ({"table": "bank_transactions", "row_id": 71, "operation": "insert"},
               {"table": "bank_accounts", "row_id": 72, "operation": "update"})
    writes, errors = impact_journal.observe_journal_posting(
        object(), records, scope, source_models={}, audit_targets={})
    assert writes == ()
    assert [(item.code, item.row) for item in errors] == [
        ("UNDECLARED_OR_AMBIGUOUS_EFFECT", RowRef("bank_transactions", 71)),
        ("UNDECLARED_OR_AMBIGUOUS_EFFECT", RowRef("bank_accounts", 72)),
    ]


def test_bank_composition_preserves_all_record_order_and_both_observers_errors(monkeypatch):
    # Test only the routing seam: the genuine bank/GL observers are separately
    # exercised by physical HTTP tests (never replace them in those tests).
    scope = _comparison_scope()
    db = object()
    bank_fact = {"table": "bank_transactions", "row_id": 71}
    journal_fact = {"table": "account_moves", "row_id": 81}
    unknown = {"table": "wrong_table", "row_id": 91}
    bank_cache = {"table": "bank_accounts", "row_id": 72}
    sources, audits, partners, resolvers = ({"asset": object()}, {"asset": "fixed_assets"},
                                            {"asset": object()}, {"asset": object()})
    bank_write, journal_write, bank_error, journal_error = (object(), object(), object(), object())
    seen = []

    def bank_part(actual_db, records, actual_scope):
        assert actual_db is db and actual_scope is scope
        seen.append(("bank", records))
        return (bank_write,), (bank_error,)

    def journal_part(actual_db, records, actual_scope, **kwargs):
        assert actual_db is db and actual_scope is scope
        seen.append(("journal", records))
        assert kwargs == {"source_models": sources, "audit_targets": audits,
                          "partner_models": partners, "source_resolvers": resolvers}
        return (journal_write,), (journal_error,)

    monkeypatch.setattr(impact_bank, "observe_bank_registration", bank_part)
    monkeypatch.setattr(impact_bank, "observe_journal_posting", journal_part)
    result = impact_bank.observe_bank_and_journal_posting(
        db, (bank_fact, journal_fact, unknown, bank_cache), scope,
        source_models=sources, audit_targets=audits, partner_models=partners, source_resolvers=resolvers)
    assert seen == [("bank", (bank_fact, bank_cache)), ("journal", (journal_fact, unknown))]
    assert result == ((bank_write, journal_write), (bank_error, journal_error))

"""Bank source selectors are shared by, not owned by, either command or impact."""

import ast
import inspect

from commands import bank_reconcile, bank_reconciliation_observations, impact_bank_fee, impact_bank_statement
from services import bank_fee_source, bank_reconciliation_source, bank_statement_source


def _imports(module):
    tree = ast.parse(inspect.getsource(module))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def test_bank_reconciliation_has_one_read_source_owner():
    for module in (bank_fee_source, bank_reconciliation_source, bank_statement_source):
        assert not any(name == "commands" or name.startswith("commands.") for name in _imports(module))
    for module in (impact_bank_fee, impact_bank_statement):
        assert "commands.bank_reconcile" not in _imports(module)

    assert bank_reconcile.prepare_statement_import is impact_bank_statement.prepare_statement_import is bank_statement_source.prepare_statement_import
    assert bank_reconcile.prepare_reconciliation_creation is impact_bank_statement.prepare_reconciliation_creation is bank_reconciliation_observations.prepare_reconciliation_creation
    assert bank_reconcile.prepare_existing_reconciliation is impact_bank_statement.prepare_existing_reconciliation is bank_reconciliation_observations.prepare_existing_reconciliation
    assert bank_reconcile.ReconcileBank.contract.validation[0].run is bank_reconciliation_observations.prepare_reconciliation_creation
    for command in (bank_reconcile.ForceMatchBankReconciliation, bank_reconcile.ConfirmBankReconciliation):
        assert command.contract.validation[0].run is bank_reconciliation_observations.prepare_existing_reconciliation
    assert bank_reconcile.fee_confirmation_facts is impact_bank_statement.fee_confirmation_facts is bank_reconciliation_observations.fee_confirmation_facts
    assert bank_reconcile.ConfirmReconciliationFee.contract.validation[0].run is bank_reconciliation_observations.fee_confirmation_facts
    assert bank_reconcile.fee_parent_sources is impact_bank_fee.fee_parent_sources is bank_reconciliation_observations.fee_parent_sources
    assert bank_reconcile.GenerateReconciliationEntry.contract.validation[0].run is bank_reconciliation_observations.fee_parent_sources



def test_bank_reconciliation_actual_book_observation_stays_in_read_adapter():
    from lineage.loader import DECLARATION_MODULES

    actual_owner = bank_reconciliation_observations.read_actual_reconciliation_book
    assert actual_owner.__module__ == "commands.bank_reconciliation_observations"
    assert actual_owner.__module__ in DECLARATION_MODULES
    assert "services.bank_reconciliation_source" not in DECLARATION_MODULES
    # The lower source still independently reconstructs the expected bank book;
    # the actual value has an explicit typed argument, not an undeclared ORM read.
    source = bank_reconciliation_source.assert_reconciliation_source_current
    fields = [node.attr for node in ast.walk(ast.parse(inspect.getsource(source))) if isinstance(node, ast.Attribute)]
    assert "book_balance_l4" not in fields
    assert "actual_book" in inspect.signature(source).parameters



def _invalid_bank_engine_imports(source):
    """Inspect both local and module-level reads; a hidden import is still a dependency."""
    forbidden = {"engine_bank", "engine_bank_reconcile", "backend.engine_bank", "backend.engine_bank_reconcile"}
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "backend":
                names.update("backend." + alias.name for alias in node.names)
            elif node.module:
                names.add(node.module)
    return sorted(names & forbidden)


def test_bank_read_and_check_owners_do_not_import_banking_write_engines():
    from services import (
        bank_account_source, bank_action_source, bank_book_balance, bank_fee_source,
        bank_independent_evidence, bank_reversal_evidence, bank_voucher_source,
        payment_entry, receipt_entry, repayment_facts, reconciliation_inputs,
    )
    from engine_bank import require_bank_account as engine_account_reader
    from engine_bank_reconcile import (
        reconciliation_inputs as engine_reconciliation_inputs,
        calculate_reconciliation_balances as engine_adjusted_reader,
        plan_statement_matches as engine_matching_plan,
        _seed_direction as engine_seed_direction,
    )

    for module in (
        bank_account_source, bank_action_source, bank_book_balance, bank_fee_source,
        bank_independent_evidence, bank_reversal_evidence, bank_voucher_source,
        bank_reconciliation_source, bank_statement_source, reconciliation_inputs,
        payment_entry, receipt_entry, repayment_facts, bank_reconciliation_observations, impact_bank_statement,
    ):
        assert not _invalid_bank_engine_imports(inspect.getsource(module)), module.__name__
    assert engine_account_reader is bank_account_source.require_bank_account
    assert engine_reconciliation_inputs is bank_reconciliation_source.reconciliation_inputs
    assert engine_adjusted_reader is bank_reconciliation_source.calculate_reconciliation_balances
    assert engine_matching_plan is reconciliation_inputs.plan_statement_matches
    assert engine_seed_direction is reconciliation_inputs.seed_direction
    # Negative controls for a module-level alias and two hidden local imports.
    assert _invalid_bank_engine_imports("import engine_bank as writing") == ["engine_bank"]
    assert _invalid_bank_engine_imports(
        "def f():\n    from engine_bank_reconcile import BankReconcileEngine\n"
    ) == ["engine_bank_reconcile"]
    assert _invalid_bank_engine_imports("from backend import engine_bank") == ["backend.engine_bank"]
    assert not _invalid_bank_engine_imports("from services.bank_account_source import require_bank_account")

"""The original-binding field is legal only on first insert of that real relation."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from commands.impact_contract import (
    LedgerScope, ObservedWrite, Operation, ResultProof, RowRef, WriteRole, check_actual_impact,
)
from commands.impact_intake_evidence import AUDIT, EXTRACTED, FACTS, ROOT, _resolve
from crud import intake_business


@pytest.mark.parametrize(('command', 'table', 'fields', 'audit_operation'), [
    ('SaveIntakeBusinessFacts', FACTS, frozenset({'revision', 'facts'}), 'confirm_facts'),
    ('ExtractInvoiceIntake', EXTRACTED, frozenset({'result'}), 'extract'),
])
def test_first_insert_links_one_authorized_original_but_update_cannot_rebind(
        monkeypatch, command, table, fields, audit_operation):
    # This exercises the actual shared comparison and local resolver with synthetic
    # typed records. The real HTTP authorization and physical database are covered separately.
    scope = LedgerScope(11, 'ledger-test', 'workspace-test', 'instance-test', 'restore-test', 'user-test',
                        'session-test', lifecycle_revision=1, session_kind='browser',
                        membership_generation='workspace_admin')
    source = SimpleNamespace(id=19, extraction=None)
    monkeypatch.setattr(intake_business, 'require_intake', lambda *_: source)
    monkeypatch.setattr(intake_business, 'get_business', lambda *_: None)
    cmd = type(command, (), {'intake_id': source.id})()
    original = RowRef(ROOT, source.id)
    child = RowRef(table, 7)
    result = (ResultProof('intake', original, scope, True),)
    audit = ObservedWrite(AUDIT, RowRef(AUDIT, 8), Operation.INSERT, WriteRole.AUDIT, scope,
                          related=frozenset({original}), attributes=(('operation', audit_operation),
                                                                      ('entity_type', 'invoice_intake')))
    initial = ObservedWrite(table, child, Operation.INSERT, WriteRole.EVIDENCE, scope,
                            changed_fields=fields | {'intake_id'}, related=frozenset({original}))
    insert_plan = _resolve(cmd, None, scope)
    assert not check_actual_impact(insert_plan, (initial, audit), result)
    wrong_root = replace(initial, related=frozenset({RowRef(ROOT, 20)}))
    assert 'UNDECLARED_OR_AMBIGUOUS_EFFECT' in {e.code for e in check_actual_impact(insert_plan, (wrong_root, audit), result)}
    row = SimpleNamespace(id=child.id)
    source.extraction = row
    monkeypatch.setattr(intake_business, 'get_business', lambda *_: row)
    update_plan = _resolve(cmd, None, scope)
    updated = replace(initial, operation=Operation.UPDATE, changed_fields=fields)
    assert not check_actual_impact(update_plan, (updated, audit), result)
    rebind = replace(updated, changed_fields=fields | {'intake_id'})
    assert 'UNDECLARED_OR_AMBIGUOUS_EFFECT' in {e.code for e in check_actual_impact(update_plan, (rebind, audit), result)}

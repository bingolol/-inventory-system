"""总账读身份归独立只读层，未核实旧总账不得因查询被认领。"""
import ast
from pathlib import Path

import finance_integration
import pytest
from errors import BusinessError, ErrorCode
from models import Account
from models_finance import Ledger
from services import general_ledger_identity as identity
from tests.integration.test_ledger_identity import _default, _physical_snapshot


def test_ledger_read_owner_is_single_and_does_not_import_posting_layer():
    assert finance_integration.get_existing_ledger is identity.get_existing_ledger
    assert finance_integration.get_existing_ledger_id is identity.get_existing_ledger_id
    path = Path(__file__).resolve().parents[2] / "backend/services/general_ledger_identity.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "finance_integration" not in imports and "engine_journal" not in imports
    assert not {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} & {
        "add", "delete", "commit", "flush", "post", "reverse",
    }


@pytest.mark.parametrize("verified", [True, False])
def test_read_uses_permanent_identity_never_claims_legacy_code(client, db, verified):
    book = _default(client)
    account = db.get(Account, book["id"])
    ledger = db.query(Ledger).filter_by(account_uid=account.ledger_uid).one()
    before = _physical_snapshot(db.get_bind())
    assert identity.get_existing_ledger(db, account.id).id == ledger.id
    assert identity.get_existing_ledger_id(db, account.id) == ledger.id
    assert _physical_snapshot(db.get_bind()) == before
    db.load_history((ledger, {"account_uid": None}),
                    (account, {"gl_ownership_verified": verified}))
    before = _physical_snapshot(db.get_bind())
    for read in (identity.get_existing_ledger, identity.get_existing_ledger_id):
        with pytest.raises(BusinessError) as err:
            read(db, account.id)
        assert err.value.code == ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED
    assert _physical_snapshot(db.get_bind()) == before


def test_unknown_account_read_contract(client, db):
    _default(client)
    before = _physical_snapshot(db.get_bind())
    assert identity.get_existing_ledger(db, 999999) is None
    with pytest.raises(BusinessError) as err:
        identity.get_existing_ledger_id(db, 999999)
    assert err.value.code == ErrorCode.VALIDATION_ERROR
    assert _physical_snapshot(db.get_bind()) == before


def test_services_read_ledger_identity_from_read_owner_not_posting_module():
    root = Path(__file__).resolve().parents[2] / "backend/services"
    read_names = {"get_existing_ledger", "get_existing_ledger_id", "_bound_general_ledger"}
    violations = []
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        posting_aliases = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("finance_integration"):
                if read_names & {alias.name for alias in node.names} or any(alias.name == "*" for alias in node.names):
                    violations.append((path.name, node.lineno))
            elif isinstance(node, ast.Import):
                posting_aliases.update(
                    alias.asname or alias.name
                    for alias in node.names if alias.name.endswith("finance_integration")
                )
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and node.attr in read_names
                    and isinstance(node.value, ast.Name) and node.value.id in posting_aliases):
                violations.append((path.name, node.lineno))
    assert not violations, f"读侧不得借用过账层的身份入口：{violations}"

"""The field mapping lives below posting, reading and independent verification."""
import ast
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import Numeric

from account_codes import TAXES_PAYABLE
from domain.opening_entries import OPENING_CREDITS, OPENING_DEBITS, OPENING_FIELDS, opening_ledger_entries
from models import OpeningBalance

_ROOT = Path(__file__).resolve().parents[2] / "backend"


def test_opening_mapping_matches_model_and_has_no_reporting_dependency():
    model_fields = {column.name[:-3] for column in OpeningBalance.__table__.columns
                    if column.name.endswith("_l1") and isinstance(column.type, Numeric)}
    mapping = (*OPENING_DEBITS, *OPENING_CREDITS)
    assert len(mapping) == len({code for code, _field in mapping}) == len(model_fields) == 13
    assert set(OPENING_FIELDS) == model_fields
    assert dict(mapping)[TAXES_PAYABLE] == "tax_payable"
    assert opening_ledger_entries(SimpleNamespace(tax_payable=Decimal("5"))) == [
        {"account_code": TAXES_PAYABLE, "field": "tax_payable", "side": "credit", "amount": Decimal("5")},
    ]

    def imported_from(rel):
        tree = ast.parse((_ROOT / rel).read_text(encoding="utf-8"))
        return {(node.module or "", alias.name) for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) for alias in node.names}

    domain_imports = imported_from("domain/opening_entries.py")
    assert not any(module.startswith(("reports", "crud", "services", "commands", "routers"))
                   for module, _name in domain_imports)
    for rel, symbols in {
        "commands/impact_opening_create.py": {"OPENING_FIELDS", "opening_ledger_entries"},
        "services/opening_balance_rebuild.py": {"OPENING_DEBITS", "OPENING_CREDITS", "OPENING_FIELDS"},
        "crud/finance/_snapshot.py": {"opening_ledger_entries"},
    }.items():
        imports = imported_from(rel)
        assert {("domain.opening_entries", symbol) for symbol in symbols} <= imports
        assert not any(name in symbols and module in {"crud.finance.opening_balances", "opening_balances"}
                       for module, name in imports)
    assert not any(module.startswith("reports") for module, _name in
                   imported_from("crud/finance/opening_balances.py"))

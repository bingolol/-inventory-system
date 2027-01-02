"""Keep three distinct bank proofs independent; HTTP behavior is tested separately."""
import ast
from pathlib import Path


BACKEND = Path(__file__).resolve().parents[2] / "backend"
BOUNDARIES = {"bank_source", "bank_voucher_source", "bank_reversal_evidence"}


def _bank_proof_imports(source, *, in_services=False):
    """Identify direct imports (including local imports and sibling syntax)."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if in_services and node.level == 1:
                module = "services" + ("." + module if module else "")
            names.add(module)
            if module == "services":
                names.update(f"services.{alias.name}" for alias in node.names)
    return {name for name in BOUNDARIES if f"services.{name}" in names}


def test_bank_proofs_do_not_depend_on_one_another():
    # Current claim eligibility, historical ownership, and complete cash
    # reversal are different predicates. Common lower-level helpers are fine;
    # importing one of these proofs into another risks conflating them.
    for name in sorted(BOUNDARIES):
        source = (BACKEND / "services" / f"{name}.py").read_text(encoding="utf-8")
        assert _bank_proof_imports(source, in_services=True) == set(), name


def test_bank_voucher_consumers_import_own_evidence_directly():
    expected = {
        "commands/impact_journal_repair.py": "bank_reversal_evidence",
        "services/bank_book_balance.py": "bank_voucher_source",
        "services/bank_independent_evidence.py": "bank_voucher_source",
    }
    for path, owner in expected.items():
        source = (BACKEND / path).read_text(encoding="utf-8")
        assert _bank_proof_imports(source, in_services=path.startswith("services/")) == {owner}, path


def test_bank_proof_import_check_catches_hidden_sibling_imports():
    source = """def unsafe():
    from services.bank_source import resolve_bank_sources
    from services import bank_voucher_source as historical
    from . import bank_reversal_evidence
    """
    assert _bank_proof_imports(source, in_services=True) == BOUNDARIES
    assert _bank_proof_imports("from services.accounting_periods import get_ledger") == set()
